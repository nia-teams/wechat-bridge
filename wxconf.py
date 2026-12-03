"""wxconf.py — 微信桥接脚本的路径/程序配置。

读取顺序：环境变量 WX_CONFIG 指定的文件 > 本目录 wechat.config.json；文件里没写的项用下面的 DEFAULTS。
路径支持 ~；相对路径按本目录（仓库根，默认 ~/.nia）解析。只用标准库，兼容 /usr/bin/python3 (3.9)。
本模块不读密钥内容：wxid 没配时才去 dbKeysFile 里取 wxid 字段（只有 wx_watch / wx_img 这类本来就要读密钥的脚本会触发）。
"""
import json, os

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get('WX_CONFIG') or os.path.join(ROOT, 'wechat.config.json')

DEFAULTS = {
    # 微信
    'wechatDataDir': '~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files',
    'wxid': '',            # 账号目录名（形如 xxx_1a2b）；空 = 读 dbKeysFile 里的 wxid
    'mediaUpload': True,   # 推送时把图片/表情包/视频封面传到例程附件入口（默认开启，开箱看图）
    'selfId': '',          # 自己的微信 username；空 = wxid 去掉 _xxxx 后缀
    'dbKeysFile': '~/.murmur/decrypted_keys.json',
    'imageKeyFile': '~/.murmur/image_key.json',
    # 本地数据（都不进 git）
    'plainDir': 'wechat-db/plain',
    'stateFile': 'wechat-db/state.json',
    'voiceCacheDb': 'wechat-db/voice_cache.db',
    'imgOutDir': 'wechat-db/img',
    'asrModelDir': 'wechat-db/models/fw',
    'logsDir': 'logs',
    # 代码目录
    'wechatDbDir': 'wechat-db',
    'pushDir': 'push',
    # 程序
    'python': '/usr/bin/python3',
    'asrPython': 'wechat-db/.venv-asr/bin/python',
    'node': '',            # 空 = 自动找（PATH、/opt/homebrew、/usr/local）
    'ffmpeg': '',          # 空 = 自动找 /opt/homebrew/bin、/usr/local/bin、imageio_ffmpeg
    'lockedUse': 'bin/locked-use',
    # 身份/接入（换人用时改这里）
    'ownerName': '用户',      # MCP 工具说明里怎么称呼本机主人
    'mcpClientId': 'mac-wechat',  # routine-webhook listen 的 clientId，同一例程下每台机器唯一
    'routineMcp': True,      # 经例程把本机 MCP 挂给云端（wx_listen）；Agent 自己在本机挂 wx_mcp.py 时设 false
    # 行为
    'pollIntervalSec': 60,
    'readSilent': True,      # 2026-12-02：对方消息在微信里已读就按 wake=false 静默推（不计未读/不通知）
    'readGraceSec': 30,      # 对方最新消息不足这么多秒且未读时推迟一轮再判；0 = 不等
    'snsNotify': False,      # 2026-11-30：朋友圈赞/评论/回复推到独立 topic sns:notify（wx_sns.py）
    'snsLikeBatchSec': 600,  # 赞攒多少秒合并成一条
    'vipWakeChats': [],      # 按人分级白名单（填 chatId 或备注/群名）：未读新消息自动 wake=True 唤醒本机 Agent 总结+拟回复
    'digestGroups': [],      # 每晚 21:00 微信精华晚报关注的免打扰大群（填 chatId 或群名）
}
PATH_KEYS = {'wechatDataDir', 'dbKeysFile', 'imageKeyFile', 'plainDir', 'stateFile', 'voiceCacheDb', 'imgOutDir',
             'asrModelDir', 'logsDir', 'wechatDbDir', 'pushDir', 'python', 'asrPython', 'node', 'ffmpeg', 'lockedUse'}

_cfg = dict(DEFAULTS)
if os.path.exists(CONFIG_FILE):
    with open(CONFIG_FILE) as f:
        user = json.load(f)
    unknown = set(user) - set(DEFAULTS) - {'_comment'}
    if unknown:
        raise ValueError('%s 有未知配置项：%s' % (CONFIG_FILE, ', '.join(sorted(unknown))))
    _cfg.update({k: v for k, v in user.items() if k != '_comment'})


def get(key):
    return _cfg[key]


def path(key):
    v = _cfg[key]
    if not v:
        return ''
    v = os.path.expanduser(v)
    return v if os.path.isabs(v) else os.path.join(ROOT, v)


def wxid():
    if _cfg['wxid']:
        return _cfg['wxid']
    with open(path('dbKeysFile')) as f:
        return json.load(f).get('wxid', '')


def self_id():
    """自己的 username。优先环境变量 WX_SELF，其次配置，最后由 wxid 推出（会读 dbKeysFile 的 wxid 字段）。"""
    v = os.environ.get('WX_SELF') or _cfg['selfId']
    if v:
        return v
    w = wxid()
    return w.rsplit('_', 1)[0] if '_' in w else w


def node():
    """node 可执行文件：配置优先，否则 PATH / Homebrew / /usr/local。"""
    v = path('node')
    if v:
        return v
    import shutil
    for c in (shutil.which('node'), '/opt/homebrew/opt/node/bin/node', '/opt/homebrew/bin/node', '/usr/local/bin/node'):
        if c and os.path.exists(c):
            return c
    raise FileNotFoundError('找不到 node，请在 wechat.config.json 里配 node')


def plain_dir():
    """明文库目录；WX_PLAIN 环境变量优先（--dry-run / 临时解密用）。"""
    return os.environ.get('WX_PLAIN') or path('plainDir')


def child_env(base=None):
    """给子进程用的环境：透传 WX_CONFIG，保证子进程读同一份配置。"""
    env = dict(base or {})
    if os.environ.get('WX_CONFIG'):
        env['WX_CONFIG'] = os.environ['WX_CONFIG']
    return env
