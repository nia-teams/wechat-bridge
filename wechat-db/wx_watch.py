#!/usr/bin/env python3
"""wx_watch.py — 读微信本地数据库盯新消息（不截屏、不碰键鼠，锁屏可用）。

每 INTERVAL 秒：解密 session/contact/有变动的 message 库（主库 + WAL），
找出上次之后有新消息的会话，过滤掉公众号、折叠群、免打扰群（被 @ 的除外）、自己发的，
有新消息就按会话推到 Nia Teams Webhook Routine（topicKey=wx:<会话id>，每个会话一个群），然后继续盯。
状态存在 state.json：每个会话已报到的 create_time。首次运行只建基线不报。
用法：python3 -u wx_watch.py [--once] [--baseline-hours N]
"""
import ctypes, ctypes.util, hashlib, hmac, json, os, sqlite3, struct, sys, time

HOME = os.path.expanduser('~')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wxconf
sys.path.insert(0, wxconf.path('pushDir'))
import routine_push
import wx_media
import wx_sns
MEDIA = bool(wxconf.get('mediaUpload')) or os.environ.get('WX_MEDIA') == '1'
SNS = bool(wxconf.get('snsNotify')) or os.environ.get('WX_SNS') == '1'  # 2026-11-30 朋友圈互动推送
routine_push.use('wechat')
BASE = wxconf.path('wechatDbDir')
PLAIN = wxconf.plain_dir()  # --dry-run 测试时用独立目录，避免和常驻进程抢写
# 2026-11-26：不再附带「最近上下文」（例程会话里已有完整上下文），每次只推上次推送以来的增量，含我自己发的。
# 只有我发的增量：立即以 wake=false 静默推送（只进群上下文，不唤醒例程 Agent）。
# 2026-11-30：含对方消息的改为 wake="human"——只提醒人（未读/排序/推送），不唤醒 AI。
# 2026-12-02：含对方消息、但在微信里已读（session.unread_count==0 且 last_clear_unread_timestamp ≥ 本批最新一条对方消息）
#   → 也按 wake=false 静默推（主人正在聊天窗口里时不再计未读/通知）。开关 readSilent；
#   常驻模式下对方最新消息不足 readGraceSec 秒且未读的，推迟一轮再判（每会话最多一次），给微信清未读留时间。

STATE = wxconf.path('stateFile')
KEYS = json.load(open(wxconf.path('dbKeysFile')))
WXID = wxconf.get('wxid') or KEYS.get('wxid', '')
SELF = os.environ.get('WX_SELF') or wxconf.get('selfId') or (WXID.rsplit('_', 1)[0] if '_' in WXID else WXID)
ROOT = os.path.join(wxconf.path('wechatDataDir'), WXID, 'db_storage')
INTERVAL = int(wxconf.get('pollIntervalSec'))
READ_SILENT = bool(wxconf.get('readSilent'))
READ_GRACE = int(wxconf.get('readGraceSec'))


def resolve_wake(ch, vip_chats=None):
    """按消息已读状态与 VIP 白名单决定推送唤醒级别：
    - 自己发的或已在微信里读过 -> False（静默留痕/归档）
    - 命中 vip_chats（精确匹配 chatId/名称，或长度>=2 的名称子串匹配）-> True（自动唤醒本机 Agent 拟回复）
    - 其余未读 -> 'human'（只置顶提醒人，0 Token 不唤醒 AI）
    """
    if ch.get('event') == 'self_reply' or ch.get('read'):
        return False
    if vip_chats:
        cid = str(ch.get('id') or '').strip().lower()
        cname = str(ch.get('chat') or '').strip().lower()
        for raw in vip_chats:
            pat = str(raw or '').strip().lower()
            if not pat:
                continue
            if pat == cid or pat == cname or (len(pat) >= 2 and pat in cname):
                return True
    return 'human'

PAGE, SALT, RESERVE, HMAC_SZ, IV = 4096, 16, 80, 64, 16
HDR = b'SQLite format 3\x00'
cc = ctypes.CDLL(ctypes.util.find_library('System'))

try:
    import zstandard
    _zd = zstandard.ZstdDecompressor()
except Exception:
    _zd = None

SKIP = {'brandsessionholder', 'brandservicesessionholder', '@placeholder_foldgroup', 'notifymessage',
        'fmessage', 'floatbottle', 'medianote', 'weixin', 'newsapp', 'qqmail', 'tmessage', 'qmessage'}
TYPES = {1: '', 3: '[图片]', 34: '[语音]', 42: '[名片]', 43: '[视频]', 47: '[表情]', 48: '[位置]',
         49: '[链接/文件]', 50: '[通话]', 10000: '[系统消息]', 10002: '[撤回]'}


def aes(key, iv, data):
    out = ctypes.create_string_buffer(len(data)); n = ctypes.c_size_t(0)
    if cc.CCCrypt(1, 0, 0, key, len(key), iv, data, len(data), out, len(data), ctypes.byref(n)) != 0:
        raise RuntimeError('CCCrypt failed')
    return out.raw[:n.value]


def dec_page(key, page, pgno):
    off = SALT if pgno == 1 else 0
    plain = aes(key, page[PAGE - RESERVE:PAGE - RESERVE + IV], page[off:PAGE - RESERVE])
    return (HDR + plain if pgno == 1 else plain) + page[PAGE - RESERVE:]


def decrypt(rel):
    """主库 + WAL 解成一个明文 SQLite，返回路径。"""
    key = bytes.fromhex(KEYS['keys_by_db'][rel])
    src = os.path.join(ROOT, rel)
    buf = open(src, 'rb').read()
    pages = {i + 1: buf[i * PAGE:(i + 1) * PAGE] for i in range(len(buf) // PAGE)}
    out = {n: dec_page(key, p, n) for n, p in pages.items()}
    size = len(pages)
    wal = src + '-wal'
    if os.path.exists(wal) and os.path.getsize(wal) > 32:
        w = open(wal, 'rb').read()
        s1, s2 = struct.unpack('>II', w[16:24])
        pend, pos, fsz = {}, 32, 24 + PAGE
        while pos + fsz <= len(w):
            pgno, commit, fs1, fs2 = struct.unpack('>IIII', w[pos:pos + 16])
            if (fs1, fs2) != (s1, s2):
                break
            pend[pgno] = w[pos + 24:pos + fsz]
            if commit:
                for n, p in pend.items():
                    try:
                        out[n] = dec_page(key, p, n)
                    except Exception:
                        pass
                pend = {}; size = commit
            pos += fsz
    dst = os.path.join(PLAIN, os.path.basename(rel))
    tmp = dst + '.tmp'
    p1 = bytearray(out[1]); p1[18:20] = b'\x01\x01'; out[1] = bytes(p1)  # 关掉 WAL 模式，免得明文副本生成 -wal/-shm
    with open(tmp, 'wb') as f:
        for n in range(1, size + 1):
            f.write(out.get(n, b'\0' * PAGE))
    for ext in ('-wal', '-shm'):
        if os.path.exists(dst + ext):
            os.remove(dst + ext)
    os.replace(tmp, dst)
    return dst


def mt(rel):
    p = os.path.join(ROOT, rel); t = 0
    for q in (p, p + '-wal'):
        if os.path.exists(q):
            t = max(t, os.path.getmtime(q))
    return t


def raw_xml(content, ct):
    if isinstance(content, bytes):
        if ct == 4 and _zd:
            try:
                return _zd.decompress(content, max_output_size=1 << 22).decode('utf-8', 'replace')
            except Exception:
                return ''
        return content.decode('utf-8', 'replace')
    return content or ''


def log(ev):
    print(json.dumps(ev, ensure_ascii=False), flush=True)


_res = {}


def res_db():
    """message_resource.db 有变动才重解，给 wx_media 找图片/视频文件 md5。"""
    rel = 'message/message_resource.db'
    m = mt(rel)
    p = os.path.join(PLAIN, 'message_resource.db')
    if _res.get('mt') != m or not os.path.exists(p):
        decrypt(rel); _res['mt'] = m
    return p


def text_of(row):
    ltype, content, ct = row
    base = ltype & 0xFFFFFFFF
    if isinstance(content, bytes):
        if ct == 4 and _zd:
            try:
                content = _zd.decompress(content, max_output_size=1 << 22).decode('utf-8', 'replace')
            except Exception:
                content = ''
        else:
            content = content.decode('utf-8', 'replace')
    content = content or ''
    sender = None
    if ':\n' in content[:80] and not content.startswith('<'):
        sender, content = content.split(':\n', 1)
    label = TYPES.get(base, '[消息]')
    if base == 1:
        return sender, content.strip()
    if base == 48:
        try:
            from wx_loc import parse_location
            return sender, parse_location(content) or label
        except Exception:
            return sender, label
    if base == 49:
        import re, html as _html
        def _tag(tag):
            m = re.search(rf'<{tag}>(.*?)</{tag}>', content, re.S)
            if not m:
                return ''
            v = re.sub(r'^<!\[CDATA\[|\]\]>$', '', m.group(1).strip())
            return _html.unescape(v).strip()
        title = _tag('title')
        st = (ltype >> 32)
        if st == 19:
            try:
                from wx_record import parse_record
                rec = parse_record(content)
                if rec:
                    return sender, rec
            except Exception:
                pass
        if st == 57:
            # 2026-11-30：带上被引用的那句（微信样式「回复 某人：原话」），取不到再退回 [引用回复]
            q = ''
            rm = re.search(r'<refermsg>(.*?)</refermsg>', content, re.S)
            if rm:
                blk = rm.group(1)
                def _rt(tag):
                    m = re.search(rf'<{tag}>(.*?)</{tag}>', blk, re.S)
                    return _html.unescape(re.sub(r'^<!\[CDATA\[|\]\]>$', '', m.group(1).strip())).strip() if m else ''
                rt, who, body = _rt('type'), _rt('displayname'), _rt('content')
                if rt == '1':
                    body = re.sub(r'^[^:\n<]{1,64}:\n', '', body)  # 群消息原文带「wxid:\n」前缀
                elif rt == '49':
                    t2 = re.search(r'<title>(.*?)</title>', body, re.S)
                    body = _html.unescape(re.sub(r'^<!\[CDATA\[|\]\]>$', '', t2.group(1).strip())) if t2 else '[链接/文件]'
                else:
                    body = TYPES.get(int(rt) if rt.isdigit() else -1, '[消息]') or '[消息]'
                body = re.sub(r'\s+', ' ', body).strip()
                if len(body) > 60:
                    body = body[:60] + '…'
                if body:
                    q = '「回复 %s：%s」' % (who, body) if who else '「回复：%s」' % body
            return sender, (title + ' ' + (q or '[引用回复]')).strip()
        src_name = _tag('sourcedisplayname') or _tag('appname')
        url = _tag('url')
        head = f'[链接/文件·{src_name}]' if src_name else '[链接/文件]'
        parts = [head]
        if title:
            parts.append(title)
        if url:
            parts.append(url)
        return sender, ' '.join(parts).strip()
    if base == 10000:
        import re
        return sender, re.sub(r'<[^>]+>', '', content).strip()[:200]
    if base == 50:
        import re
        t = re.search(r'<msg><!\[CDATA\[(.*?)\]\]></msg>', content, re.S)
        return sender, ('[通话] ' + (t.group(1).strip() if t else '')).strip()
    return sender, label



VOICE_PY = os.path.join(BASE, 'wx_voice.py')


def voice_key(cid, sid, lid, ctime):
    if sid:
        return f"{cid}:s:{int(sid)}"
    return f"{cid}:l:{int(ctime)}:{int(lid or 0)}"


def load_voice_cache():
    cp = wxconf.path('voiceCacheDb')
    if not os.path.exists(cp):
        return {}
    try:
        c = sqlite3.connect(f'file:{cp}?mode=ro', uri=True, timeout=3)
        try:
            return dict(c.execute("SELECT cache_key, text FROM transcripts WHERE text IS NOT NULL AND text != ''"))
        finally:
            c.close()
    except Exception:
        return {}


def transcribe_voices(vreqs, state):
    """vreqs: list of {'id': k, 'chatId': u, 'svrId': sid, 'localId': lid, 'createTime': ctime}."""
    if not vreqs or not os.path.exists(VOICE_PY):
        return {}
    cache = load_voice_cache()
    out = {}
    need = []
    for r in vreqs:
        if r['id'] in cache:
            out[r['id']] = cache[r['id']]
        else:
            need.append(r)
    if not need:
        return out
    asr_py = wxconf.path('asrPython')
    if not asr_py or not os.path.exists(asr_py):
        return out
    try:
        rel = 'message/media_0.db'
        mp = os.path.join(PLAIN, 'media_0.db')
        if rel in KEYS.get('keys_by_db', {}):
            if mt(rel) > state.get('msgdb_mt', {}).get(rel, 0) or not os.path.exists(mp):
                decrypt(rel)
                state.setdefault('msgdb_mt', {})[rel] = mt(rel)
        import subprocess
        proc = subprocess.run([wxconf.path('asrPython'), VOICE_PY], input=json.dumps({'items': need, 'mediaDb': mp if os.path.exists(mp) else None, 'refresh': False}),
                              text=True, capture_output=True, timeout=180)
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            for k, v in (data.get('transcripts') or {}).items():
                if v.get('text'):
                    out[k] = v['text']
        still = [r for r in need if r['id'] not in out and (time.time() - r.get('createTime', 0)) < 30]
        if still and rel in KEYS.get('keys_by_db', {}):
            time.sleep(3)
            decrypt(rel)
            state.setdefault('msgdb_mt', {})[rel] = mt(rel)
            proc2 = subprocess.run([wxconf.path('asrPython'), VOICE_PY], input=json.dumps({'items': still, 'mediaDb': mp if os.path.exists(mp) else None, 'refresh': False}),
                                   text=True, capture_output=True, timeout=180)
            if proc2.returncode == 0 and proc2.stdout.strip():
                data2 = json.loads(proc2.stdout.strip().splitlines()[-1])
                for k, v in (data2.get('transcripts') or {}).items():
                    if v.get('text'):
                        out[k] = v['text']
    except Exception as e:
        print(json.dumps({'event': 'voice_asr_error', 'error': repr(e)}, ensure_ascii=False), flush=True)
    return out


def call_connected(item):
    """已接通的通话气泡（通话时长 xx / 已在其它设备接听）。未接、取消、拒绝不算。"""
    t = item.get('text', '')
    return item.get('type') == 50 and ('通话时长' in t or '已在其它设备接听' in t)


def main():
    once = '--once' in sys.argv
    dry = '--dry-run' in sys.argv  # 只打印不推送、不写 state；配合 --once 使用
    if dry:
        once = True
    os.makedirs(PLAIN, exist_ok=True); os.chmod(PLAIN, 0o700)
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    state.pop('tracked', None)  # 11-26 短暂用过的字段，已废弃
    seen = state.setdefault('seen', {})
    if dry and '--dry-since-hours' in sys.argv:  # 仅内存里把游标往回拨，用于本地预览
        cut = time.time() - float(sys.argv[sys.argv.index('--dry-since-hours') + 1]) * 3600
        for k in seen:
            seen[k] = min(seen[k], cut)
    first = not seen
    mts = {}
    deferred = set()  # readGraceSec：本进程里已推迟过一轮的会话
    msg_dbs = sorted(k for k in KEYS['keys_by_db'] if k.startswith('message/message_') and k.endswith('.db') and k.split('_')[-1][:-3].isdigit())
    while True:
        try:
            sess = decrypt('session/session.db')
            if mt('contact/contact.db') != mts.get('contact') or not os.path.exists(os.path.join(PLAIN, 'contact.db')):
                decrypt('contact/contact.db'); mts['contact'] = mt('contact/contact.db')
            con = sqlite3.connect(sess)
            con.execute("attach ? as c", (os.path.join(PLAIN, 'contact.db'),))
            rows = con.execute("""select t.username, t.last_timestamp, t.unread_count, t.summary, coalesce(t.last_clear_unread_timestamp, 0),
                       coalesce(nullif(k.remark,''), nullif(k.nick_name,''), t.username), coalesce(k.flag,0), coalesce(k.chat_room_notify,1)
                       from SessionTable t left join c.contact k on k.username=t.username""").fetchall()
            names = dict(con.execute("select username, coalesce(nullif(remark,''), nullif(nick_name,''), username) from c.contact"))
            # 2026-11-30：payload.messages 每条带真实微信昵称 from + 头像 avatar（wx.qlogo.cn 外链，可直连），Web 按此渲染
            heads = {k: v for k, v in con.execute("select username, coalesce(nullif(small_head_url,''), nullif(big_head_url,''), '') from c.contact") if v.startswith(('http://', 'https://'))}
            con.close()
            if first:
                for u, ts, *_ in rows:
                    seen[u] = ts
                hrs = 0
                if '--baseline-hours' in sys.argv:
                    hrs = float(sys.argv[sys.argv.index('--baseline-hours') + 1])
                if hrs:
                    cut = time.time() - hrs * 3600
                    for u in seen:
                        seen[u] = min(seen[u], cut)
                json.dump(state, open(STATE, 'w'), ensure_ascii=False)
                first = False
                print(json.dumps({'event': 'baseline', 'sessions': len(seen)}), flush=True)
                if not hrs:
                    time.sleep(INTERVAL); continue
            cand = []
            for u, ts, unread, summary, clear, name, flag, notify in rows:
                if ts <= seen.get(u, 0):
                    continue
                if u in SKIP or u.startswith('gh_') or flag & 0x10000000:
                    seen[u] = ts; continue
                if not u.endswith('@chatroom') and flag & 0x200:  # 私聊免打扰：不报
                    seen[u] = ts; continue
                cand.append((u, ts, name, u.endswith('@chatroom') and notify == 0, summary, unread, clear))
            report = []
            if cand:
                opened = {}
                for rel in msg_dbs:
                    if mt(rel) > state.get('msgdb_mt', {}).get(rel, 0) or not os.path.exists(os.path.join(PLAIN, os.path.basename(rel))):
                        decrypt(rel)
                        state.setdefault('msgdb_mt', {})[rel] = mt(rel)
                    opened[rel] = sqlite3.connect(os.path.join(PLAIN, os.path.basename(rel)))
                for u, ts, name, muted, summary, unread, clear in cand:
                    tbl = 'Msg_' + hashlib.md5(u.encode()).hexdigest()
                    msgs = []
                    for rel, db in opened.items():
                        try:
                            ids = dict(db.execute("select rowid, user_name from Name2Id"))
                            for lid, svrid, lt, sid, ctime, content, ct, src in db.execute(
                                    f"select local_id, server_id, local_type, real_sender_id, create_time, message_content, WCDB_CT_message_content, source from {tbl} where create_time > ? order by sort_seq",
                                    (seen.get(u, 0),)):
                                msgs.append((ctime, ids.get(sid, ''), lt, content, ct, src, lid, svrid))
                        except sqlite3.OperationalError:
                            pass
                    msg_sel = sorted(msgs)
                    vreqs = []
                    for ctime, sender_id, lt, content, ct, src, lid, svrid in msg_sel:
                        srcs = src.decode('utf-8', 'replace') if isinstance(src, bytes) else (src or '')
                        at_me = SELF in srcs and 'atuserlist' in srcs
                        if muted and not at_me and sender_id != SELF:
                            continue
                        if (lt & 0xFFFFFFFF) == 34:
                            k = voice_key(u, svrid, lid, ctime)
                            vreqs.append({'id': k, 'chatId': u, 'svrId': svrid, 'localId': lid, 'createTime': ctime})
                    vmap = transcribe_voices(vreqs, state) if vreqs else {}
                    items = []
                    for ctime, sender_id, lt, content, ct, src, lid, svrid in msg_sel:
                        mine = sender_id == SELF
                        if mine and u == 'filehelper':  # 文件传输助手里自己传的东西不推（改动前也不推）
                            continue
                        snd, txt = text_of((lt, content, ct))
                        if (lt & 0xFFFFFFFF) == 34:
                            vt = vmap.get(voice_key(u, svrid, lid, ctime))
                            if vt:
                                txt = '[语音] ' + vt
                        srcs = src.decode('utf-8', 'replace') if isinstance(src, bytes) else (src or '')
                        at_me = SELF in srcs and 'atuserlist' in srcs
                        if muted and not at_me and not mine:
                            continue
                        uid = SELF if mine else ((snd or sender_id) if u.endswith('@chatroom') else u)
                        who = names.get(uid, uid) if (mine or u.endswith('@chatroom')) else name
                        items.append({'time': time.strftime('%H:%M', time.localtime(ctime)), 'from': who, 'avatar': heads.get(uid, ''), 'self': mine, 'ts': ctime,
                                      'text': txt[:(4000 if txt.startswith('[聊天记录·') else 500)], 'at_me': at_me, 'type': lt & 0xFFFFFFFF,
                                      '_lid': lid, '_ctime': ctime, '_svr': svrid, '_xml': raw_xml(content, ct) if (lt & 0xFFFFFFFF) == 47 else None})
                    if not msgs and not muted:
                        items.append({'time': time.strftime('%H:%M', time.localtime(ts)), 'from': None, 'text': (summary or '')[:300], 'type': -1})
                    while items and call_connected(items[-1]):  # 已接通且后面没有新消息的通话：不推
                        items.pop()
                    others = [m['ts'] for m in items if not m.get('self') and m.get('ts')]
                    read = bool(READ_SILENT and others and (unread or 0) == 0 and clear >= max(others))
                    if READ_SILENT and others and not read and not once and READ_GRACE > 0 \
                            and time.time() - max(others) < READ_GRACE and u not in deferred:
                        deferred.add(u)  # 刚到的对方消息：等下一轮看微信是否清了未读，seen 不推进
                        log({'event': 'read_defer', 'topic': routine_push.topic_key('wx', u)})
                        continue
                    deferred.discard(u)
                    seen[u] = ts
                    if items and MEDIA:
                        wx_media.attach(u, items, res_db, routine_push.PROFILE, log,
                                        uploader=(lambda *a: {'url': '/dry-run', 'name': a[2]}) if dry else None)
                    for m in items:
                        for k in ('_lid', '_ctime', '_svr', '_xml'):
                            m.pop(k, None)
                    if items:
                        report.append({'chat': name, 'id': u, 'group': u.endswith('@chatroom'), 'messages': items, 'read': read,
                                       'event': 'self_reply' if all(m.get('self') for m in items) else 'new_messages'})
                for db in opened.values():
                    db.close()
            if not dry:
                json.dump(state, open(STATE, 'w'), ensure_ascii=False)
            for ch in report:
                lines = []
                for m in ch['messages']:
                    # 正文格式不变（给 AI 的上下文）：自己仍标「我」，私聊对方不标名；结构化字段在 payload.messages
                    tag = '我' if m.get('self') else (m.get('from') if ch['group'] else None)
                    lines.append('- %s %s%s%s' % (m['time'], (tag + '：') if tag else '', '[@我] ' if m.get('at_me') else '', m['text']))
                kind = '微信群' if ch['group'] else '微信私聊'
                msg = '[%s] %s：\n%s' % (kind, ch['chat'], '\n'.join(lines))
                # 正文只有时分，跨天同一分钟发同样内容会撞 Idempotency-Key（服务端 409），把每条消息的秒级时间戳并进去
                idem = hashlib.sha256(('%s\n%s\n%s' % (ch['id'], ','.join(str(m.get('ts', '')) for m in ch['messages']), msg)).encode()).hexdigest()[:40]
                for m in ch['messages']:
                    m.pop('ts', None)
                if dry:
                    print(json.dumps({'event': 'dry_run', 'topic': routine_push.topic_key('wx', ch['id']), 'read': ch['read'], 'message': msg, 'messages': ch['messages']}, ensure_ascii=False), flush=True)
                    continue
                try:
                    topic = routine_push.topic_key('wx', ch['id'])
                    wake = resolve_wake(ch, wxconf.get('vipWakeChats'))
                    if ch['read'] and ch['event'] != 'self_reply':
                        log({'event': 'read_silent', 'topic': topic})
                    elif wake is True:
                        log({'event': 'vip_wake', 'topic': topic, 'chat': ch['chat']})
                    routine_push.push(topic, msg, title='%s · %s' % (kind, ch['chat']),
                                      payload={'source': 'wechat', 'event': ch['event'], 'chatId': ch['id'], 'chat': ch['chat'], 'group': ch['group'],
                                               'messages': ch['messages']}, idem=idem, wake=wake)
                except Exception as e:
                    print(json.dumps({'event': 'push_error', 'chat': ch['chat'], 'error': repr(e)}, ensure_ascii=False), flush=True)
            if SNS:
                try:
                    wx_sns.poll(state, decrypt=decrypt, mt=mt, names=names, heads=heads, self_id=SELF, log=log,
                                push=lambda msg, title, payload: routine_push.push(routine_push.topic_key(*wx_sns.TOPIC), msg, title=title, payload=payload, wake='human'),
                                batch_sec=int(wxconf.get('snsLikeBatchSec')), dry=dry,
                                dry_hours=float(sys.argv[sys.argv.index('--dry-since-hours') + 1]) if dry and '--dry-since-hours' in sys.argv else 0)
                except Exception as e:
                    log({'event': 'sns_error', 'error': repr(e)})
                if not dry:
                    json.dump(state, open(STATE, 'w'), ensure_ascii=False)
            if report and once and not dry:
                print(json.dumps({'event': 'new', 'chats': report}, ensure_ascii=False), flush=True)
        except Exception as e:
            print(json.dumps({'event': 'error', 'error': repr(e)}), flush=True)
            if once:
                return 1
        if once:
            return 0
        time.sleep(INTERVAL)


if __name__ == '__main__':
    sys.exit(main())
