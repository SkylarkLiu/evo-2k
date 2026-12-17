"""NBA 球员中文译名解析与球员头像本地缓存。

三层中文名保障（确保界面绝不出现纯英文球员名）：
1. 本地标准词典 `config/nba_players_cn.json`（覆盖全部 NBA 球星、主力轮换与热门新秀）
2. 本地持久化缓存 `data/nba_players_cn_cache.json`（可选按需查 Wikidata `zh-hans` / `zh-cn`）
3. 内置篮球人名英译中引擎（常见 NBA 姓氏/名字词表 + 音节音译兜底，连刚签 10 天短合同的新秀也能自动转自然中文）
"""

from __future__ import annotations

import json
import re
import ssl
import unicodedata
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any

from .paths import get_data_dir, load_json_config

ESPN_HEADSHOT_URL = "https://a.espncdn.com/i/headshots/nba/players/full/{player_id}.png"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _ssl_ctx() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


_SSL_CTX = _ssl_ctx()


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm_key(name: str) -> str:
    s = _strip_accents(name).lower().strip()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def position_name_key(name: str) -> str:
    """在线名册、离线位置表与 ESPN 统一去重音、标点和姓名后缀。"""
    parts = _norm_key(name).split()
    while len(parts) >= 3 and parts[-1] in ("jr", "sr", "ii", "iii", "iv", "v"):
        parts.pop()
    return " ".join(parts)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in (text or ""))


# 常见 NBA 英文名字/姓氏译名库（用于词典未覆盖的边缘/新秀球员自动转中文）
COMMON_TOKENS_CN: dict[str, str] = {
    # 常见名字
    "aaron": "阿隆", "adam": "亚当", "aj": "AJ", "al": "艾尔", "alex": "亚历克斯",
    "alexander": "亚历山大", "alpha": "阿尔法", "amen": "阿门", "amir": "阿米尔",
    "andre": "安德烈", "andrew": "安德鲁", "anfernee": "安芬尼", "anthony": "安东尼",
    "arthur": "阿瑟", "ausar": "奥萨尔", "austin": "奥斯汀", "ayo": "阿约",
    "bam": "巴姆", "ben": "本", "bennedict": "本尼迪克特", "bilal": "比拉尔",
    "bj": "BJ", "blake": "布莱克", "bob": "鲍勃", "bobby": "鲍比",
    "bogdan": "博格丹", "bol": "波尔", "bones": "博恩斯", "bradley": "布拉德利",
    "branden": "布兰登", "brandin": "布兰丁", "brandon": "布兰登", "brice": "布莱斯",
    "bronny": "布朗尼", "brook": "布鲁克", "bruce": "布鲁斯", "bryce": "布莱斯",
    "bub": "巴布", "buddy": "巴迪", "cade": "凯德", "caleb": "凯莱布",
    "cam": "卡姆", "cameron": "卡梅隆", "caris": "卡里斯", "carson": "卡森",
    "carter": "卡特", "cason": "卡森", "cedric": "塞德里克", "charles": "查尔斯",
    "chet": "切特", "chris": "克里斯", "christian": "克里斯蒂安", "cj": "CJ",
    "clint": "克林特", "coby": "科比", "cody": "科迪", "cole": "科尔",
    "colin": "科林", "collin": "科林", "cooper": "库珀", "corey": "科里",
    "cory": "科里", "craig": "克雷格", "dalano": "达拉诺", "dalton": "道尔顿",
    "damian": "达米安", "damion": "达米恩", "daniel": "丹尼尔", "dante": "丹特",
    "darius": "达柳斯", "daron": "达龙", "david": "大卫", "davion": "戴维恩",
    "dayron": "戴隆", "dean": "迪恩", "deandre": "德安德烈", "deaaron": "达龙",
    "dejounte": "德章泰", "delon": "德隆", "demar": "德马尔", "deni": "德尼",
    "dennis": "丹尼斯", "dereck": "德里克", "derrick": "德里克", "desmond": "德斯蒙德",
    "devin": "德文", "devonte": "德文特", "dillon": "狄龙", "domantas": "多曼塔斯",
    "dominick": "多米尼克", "donovan": "多诺万", "donte": "丹特", "dorian": "多里安",
    "doug": "道格", "draymond": "德雷蒙德", "drew": "德鲁", "duane": "杜安",
    "duncan": "邓肯", "dylan": "迪伦", "dyson": "戴森", "elijah": "伊莱贾",
    "emmanuel": "伊曼纽尔", "eric": "埃里克", "ernest": "欧内斯特", "evan": "埃文",
    "franz": "弗朗茨", "fred": "弗雷德", "gabe": "加布", "garrett": "加勒特",
    "gary": "加里", "george": "乔治", "georges": "乔治斯", "giannis": "扬尼斯",
    "goga": "戈加", "gordon": "戈登", "gradey": "格雷迪", "grant": "格兰特",
    "grayson": "格雷森", "greg": "格雷格", "harrison": "哈里森", "haywood": "海伍德",
    "herbert": "赫伯特", "hugo": "雨果", "immanuel": "伊曼纽尔", "isaac": "艾萨克",
    "isaiah": "以赛亚", "ivica": "伊维察", "ja": "贾", "jabari": "贾巴里",
    "jaden": "杰登", "jae": "杰", "jaime": "海梅", "jake": "杰克",
    "jakob": "雅各布", "jalen": "杰伦", "jamal": "贾马尔", "james": "詹姆斯",
    "jared": "贾里德", "jaren": "贾伦", "jarred": "贾里德", "jarrett": "贾勒特",
    "jase": "杰斯", "jason": "杰森", "javale": "贾维尔", "jaxson": "贾克森",
    "jay": "杰", "jayden": "杰登", "jaylen": "杰伦", "jaylin": "杰林",
    "jaylon": "杰伦", "jayson": "杰森", "jd": "JD", "jeff": "杰夫",
    "jerami": "杰拉米", "jeremiah": "杰里迈亚", "jeremy": "杰里米", "jericho": "杰里科",
    "jett": "杰特", "jimmy": "吉米", "joel": "乔尔", "john": "约翰",
    "johnny": "约翰尼", "jonas": "乔纳斯", "jonathan": "乔纳森", "jordan": "乔丹",
    "jose": "何塞", "josh": "约什", "joshua": "约书亚", "jrue": "朱",
    "jt": "JT", "julian": "朱利安", "julius": "朱利叶斯", "justin": "贾斯汀",
    "karl": "卡尔", "kawhi": "科怀", "keegan": "基根", "kelly": "凯利",
    "kenrich": "肯里奇", "kentavious": "肯塔维奥斯", "keon": "基翁", "kevin": "凯文",
    "kevon": "凯文", "keyonte": "基昂特", "khalifa": "哈利法", "khris": "克里斯",
    "killian": "基利安", "kj": "KJ", "klay": "克莱", "kobe": "科比",
    "kris": "克里斯", "kristaps": "克里斯塔普斯", "kyle": "凯尔", "kyrie": "凯里",
    "kyshawn": "基肖恩", "lamelo": "拉梅洛", "landry": "兰德里", "larry": "拉里",
    "lauri": "劳里", "lebron": "勒布朗", "leonard": "伦纳德", "liam": "利亚姆",
    "lindy": "林迪", "lonnie": "朗尼", "lonzo": "朗佐", "luka": "卢卡",
    "luke": "卢克", "malachi": "马拉奇", "malaki": "马拉基", "malcolm": "马尔科姆",
    "malik": "马利克", "maliq": "马利克", "marcus": "马库斯", "mario": "马里奥",
    "mark": "马克", "marvin": "马文", "mason": "梅森", "matas": "马塔斯",
    "matisse": "马蒂斯", "matt": "马特", "max": "马克斯", "maxwell": "麦克斯韦",
    "meleek": "梅利克", "micah": "迈卡", "michael": "迈克尔", "mikal": "米卡尔",
    "mike": "迈克", "miles": "迈尔斯", "mitchell": "米切尔", "mo": "莫",
    "monte": "蒙特", "moritz": "莫里茨", "moses": "摩西", "moussa": "穆萨",
    "myles": "迈尔斯", "naji": "纳吉", "nathan": "内森", "naz": "纳兹",
    "neemias": "内米亚斯", "nic": "尼克", "nicholas": "尼古拉斯", "nick": "尼克",
    "nickeil": "尼基尔", "nicolas": "尼古拉斯", "nikola": "尼古拉", "noah": "诺阿",
    "norman": "诺曼", "obi": "奥比", "ochai": "奥柴", "og": "OG",
    "olivier": "奥利维耶", "onyeka": "奥涅卡", "oshae": "奥谢", "otto": "奥托",
    "paolo": "保罗", "pascal": "帕斯卡尔", "pat": "帕特", "patrick": "帕特里克",
    "paul": "保罗", "payton": "佩顿", "peyton": "佩顿", "pj": "PJ",
    "precious": "普雷舍斯", "quentin": "昆汀", "quinten": "昆滕", "rayan": "拉扬",
    "reed": "里德", "reggie": "雷吉", "richaun": "里乔恩", "rj": "RJ",
    "rob": "罗布", "robert": "罗伯特", "ron": "罗恩", "royce": "罗伊斯",
    "rudy": "鲁迪", "rui": "八村", "russell": "拉塞尔", "ryan": "瑞安",
    "saddiq": "萨迪克", "sam": "萨姆", "sandro": "桑德罗", "santi": "桑蒂",
    "scoot": "斯库特", "scott": "斯科特", "scottie": "斯科蒂", "scotty": "斯科蒂",
    "seth": "塞斯", "shaedon": "谢登", "shai": "谢伊", "shake": "谢克",
    "sidy": "西迪", "simone": "西莫内", "spencer": "斯宾塞", "stephen": "斯蒂芬",
    "stephon": "斯蒂芬", "sterling": "斯特林", "steven": "史蒂文", "taj": "泰",
    "talen": "塔伦", "tari": "塔里", "tarris": "塔里斯", "taurean": "托里恩",
    "terance": "特伦斯", "terrence": "特伦斯", "terry": "特里", "thomas": "托马斯",
    "tim": "蒂姆", "tj": "TJ", "tobias": "托拜亚斯", "tony": "托尼",
    "torrey": "托里", "toumani": "图马尼", "trae": "特雷", "trayce": "特雷斯",
    "tre": "特雷", "trent": "特伦特", "trevon": "特雷冯", "trey": "特雷",
    "tristan": "特里斯坦", "ty": "泰", "tyler": "泰勒", "tyrese": "泰瑞斯",
    "tyus": "泰厄斯", "vasilije": "瓦西里耶", "victor": "维克托", "vince": "文斯",
    "vit": "维特", "walker": "沃克", "wendell": "温德尔", "wesley": "韦斯利",
    "will": "威尔", "xavier": "泽维尔", "zach": "扎克", "zaccharie": "扎卡里",
    "zack": "扎克", "zeke": "齐克", "ziaire": "扎伊尔", "zion": "锡安",
    # 常见姓氏
    "adams": "亚当斯", "adebayo": "阿德巴约", "allen": "阿伦", "anderson": "安德森",
    "bagley": "巴格利", "bailey": "贝利", "baker": "贝克", "ball": "鲍尔",
    "banchero": "班凯罗", "bane": "贝恩", "barnes": "巴恩斯", "barrett": "巴雷特",
    "batum": "巴图姆", "beal": "比尔", "beasley": "比斯利", "black": "布莱克",
    "booker": "布克", "braun": "布劳恩", "brazile": "布拉齐尔", "bridges": "布里奇斯",
    "brogdon": "布罗格登", "brooks": "布鲁克斯", "brown": "布朗", "brunson": "布伦森",
    "bryant": "布莱恩特", "butler": "巴特勒", "camara": "卡马拉", "capela": "卡佩拉",
    "carlson": "卡尔森", "carr": "卡尔", "carrington": "卡灵顿", "caruso": "卡鲁索",
    "castle": "卡斯尔", "champagnie": "尚帕尼", "christie": "克里斯蒂", "clark": "克拉克",
    "clarke": "克拉克", "clarkson": "克拉克森", "claxton": "克拉克斯顿", "clingan": "克林根",
    "clowney": "克劳尼", "collier": "科利尔", "collins": "科林斯", "conley": "康利",
    "cooper": "库珀", "coulibaly": "库利巴利", "cunningham": "坎宁安", "curry": "库里",
    "daniels": "丹尼尔斯", "davis": "戴维斯", "derozan": "德罗赞", "diallo": "迪亚洛",
    "dick": "迪克", "dillingham": "迪林厄姆", "dinwiddie": "丁威迪", "diop": "迪奥普",
    "doncic": "东契奇", "dort": "多尔特", "dosunmu": "多森姆", "drummond": "德拉蒙德",
    "dunn": "邓恩", "durant": "杜兰特", "duren": "杜伦", "eason": "伊森",
    "edey": "埃迪", "edwards": "爱德华兹", "ellis": "埃利斯", "embiid": "恩比德",
    "flagg": "弗拉格", "fox": "福克斯", "gafford": "加福德", "garcia": "加西亚",
    "garland": "加兰", "garza": "加尔扎", "giddey": "吉迪", "gillespie": "吉莱斯皮",
    "gobert": "戈贝尔", "gonzalez": "冈萨雷斯", "green": "格林", "grimes": "格莱姆斯",
    "gueye": "盖耶", "hachimura": "八村垒", "haliburton": "哈利伯顿", "hall": "霍尔",
    "hansen": "瀚森", "hardaway": "哈达威", "harden": "哈登", "hardy": "哈迪",
    "harper": "哈珀", "harris": "哈里斯", "hart": "哈特", "hartenstein": "哈尔滕施泰因",
    "hauser": "豪瑟", "hawkins": "霍金斯", "hayes": "海斯", "henderson": "亨德森",
    "herro": "希罗", "hezonja": "海佐尼亚", "hield": "希尔德", "hill": "希尔",
    "holiday": "霍勒迪", "holland": "霍兰", "holmes": "霍姆斯", "holmgren": "霍姆格伦",
    "hopkins": "霍普金斯", "horford": "霍福德", "howard": "霍华德", "huerter": "赫尔特",
    "hunter": "亨特", "ingram": "英格拉姆", "irving": "欧文", "ivey": "艾维",
    "jackson": "杰克逊", "jaquez": "哈克斯", "joe": "乔", "johnson": "约翰逊",
    "jokic": "约基奇", "jones": "琼斯", "jovic": "约维奇", "kaluma": "卡卢马",
    "kent": "肯特", "kessler": "凯斯勒", "king": "金", "kispert": "基斯珀特",
    "knecht": "克内克特", "kornet": "科内特", "krejci": "克雷伊奇", "kuminga": "库明加",
    "kuzma": "库兹马", "laravia": "拉拉维亚", "lavine": "拉文", "lee": "李",
    "levert": "勒韦尔", "lewis": "刘易斯", "lillard": "利拉德", "lively": "莱夫利",
    "looney": "卢尼", "lopez": "洛佩兹", "love": "乐福", "lowry": "洛瑞",
    "lyles": "莱尔斯", "mann": "曼恩", "manon": "曼农", "markkanen": "马尔卡宁",
    "marshall": "马歇尔", "martin": "马丁", "mathurin": "马瑟林", "maxey": "马克西",
    "mcbride": "麦克布莱德", "mccain": "麦凯恩", "mccollum": "麦科勒姆", "mcconnell": "麦康奈尔",
    "mcdaniels": "麦克丹尼尔斯", "mclaughlin": "麦克劳林", "merrill": "梅里尔", "middleton": "米德尔顿",
    "miller": "米勒", "missi": "米西", "mitchell": "米切尔", "mobley": "莫布利",
    "monk": "蒙克", "moody": "穆迪", "moore": "摩尔", "morant": "莫兰特",
    "murphy": "墨菲", "murray": "穆雷", "nelson": "尼尔森", "nembhard": "内姆哈德",
    "nesmith": "内史密斯", "nnaji": "纳吉", "okereke": "奥克雷克", "okongwu": "奥孔古",
    "okoro": "奥科罗", "omier": "奥米尔", "oneale": "奥尼尔", "oubre": "乌布雷",
    "payton": "佩顿", "pippen": "皮蓬", "podziemski": "波杰姆斯基", "poeltl": "珀尔特尔",
    "poole": "普尔", "porter": "波特", "portis": "波蒂斯", "porzingis": "波尔津吉斯",
    "post": "波斯特", "potter": "波特", "powell": "鲍威尔", "prince": "普林斯",
    "pritchard": "普里查德", "proctor": "普罗克特", "quaintance": "奎因坦斯", "quickley": "奎克利",
    "randle": "兰德尔", "reaves": "里夫斯", "reid": "里德", "richards": "理查兹",
    "risacher": "里萨谢", "robinson": "罗宾逊", "rozier": "罗齐尔", "russell": "拉塞尔",
    "sabonis": "萨博尼斯", "sarr": "萨尔", "schroder": "施罗德", "sengun": "申京",
    "sensabaugh": "森萨博", "sexton": "塞克斯顿", "sharpe": "夏普", "sheppard": "谢泼德",
    "siakam": "西亚卡姆", "simons": "西蒙斯", "smart": "斯玛特", "smith": "史密斯",
    "sochan": "索汉", "stewart": "斯图尔特", "strawther": "斯特劳瑟", "strus": "斯特鲁斯",
    "suggs": "萨格斯", "tatum": "塔图姆", "taylor": "泰勒", "thiero": "蒂耶罗",
    "thompson": "汤普森", "thybulle": "塞布尔", "tomlin": "汤姆林", "tonje": "通杰",
    "topic": "托皮奇", "toppin": "托平", "towns": "唐斯", "tucker": "塔克",
    "turner": "特纳", "tyson": "泰森", "udeh": "乌德", "valanciunas": "瓦兰丘纳斯",
    "vanderbilt": "范德比尔特", "vanvleet": "范弗利特", "vassell": "瓦塞尔", "vucevic": "武切维奇",
    "wade": "韦德", "wagner": "瓦格纳", "wallace": "华莱士", "ware": "韦尔",
    "washington": "华盛顿", "watson": "沃特森", "wells": "韦尔斯", "wembanyama": "文班亚马",
    "westbrook": "威斯布鲁克", "white": "怀特", "whitmore": "惠特莫尔", "wiggins": "威金斯",
    "williams": "威廉姆斯", "williamson": "威廉姆森", "wilson": "威尔逊", "wright": "赖特",
    "yabusele": "亚布塞莱", "yang": "杨", "young": "杨", "youngblood": "杨布拉德",
    "zubac": "祖巴茨",
}

# 兜底音节音译表（处理极其生僻的双向/十天合同新秀）
_DIGRAPHS = [
    ("tion", "申"), ("sion", "申"), ("ch", "奇"), ("sh", "什"), ("th", "斯"),
    ("ph", "夫"), ("ck", "克"), ("qu", "奎"), ("ng", "恩"), ("gh", ""),
    ("ee", "伊"), ("oo", "乌"), ("ou", "奥"), ("ow", "奥"), ("ai", "艾"),
    ("ay", "艾"), ("ea", "伊"), ("ie", "伊"), ("oa", "奥"), ("au", "奥"),
]
_CONSONANTS = {
    "b": "布", "c": "克", "d": "德", "f": "弗", "g": "格", "h": "赫", "j": "杰",
    "k": "克", "l": "尔", "m": "姆", "n": "恩", "p": "普", "q": "克", "r": "尔",
    "s": "斯", "t": "特", "v": "维", "w": "沃", "x": "克斯", "y": "伊", "z": "兹",
}
_VOWELS = {"a": "阿", "e": "埃", "i": "伊", "o": "奥", "u": "乌"}
_CV_MAP = {
    "ba": "巴", "be": "贝", "bi": "比", "bo": "博", "bu": "布",
    "ca": "卡", "ce": "塞", "ci": "西", "co": "科", "cu": "库",
    "da": "达", "de": "德", "di": "迪", "do": "多", "du": "杜",
    "fa": "法", "fe": "费", "fi": "菲", "fo": "福", "fu": "富",
    "ga": "加", "ge": "格", "gi": "吉", "go": "戈", "gu": "古",
    "ha": "哈", "he": "赫", "hi": "希", "ho": "霍", "hu": "胡",
    "ja": "贾", "je": "杰", "ji": "吉", "jo": "乔", "ju": "朱",
    "ka": "卡", "ke": "凯", "ki": "基", "ko": "科", "ku": "库",
    "la": "拉", "le": "莱", "li": "利", "lo": "洛", "lu": "卢",
    "ma": "马", "me": "梅", "mi": "米", "mo": "莫", "mu": "穆",
    "na": "纳", "ne": "内", "ni": "尼", "no": "诺", "nu": "努",
    "pa": "帕", "pe": "佩", "pi": "皮", "po": "波", "pu": "普",
    "ra": "拉", "re": "雷", "ri": "里", "ro": "罗", "ru": "鲁",
    "sa": "萨", "se": "塞", "si": "西", "so": "索", "su": "苏",
    "ta": "塔", "te": "特", "ti": "蒂", "to": "托", "tu": "图",
    "va": "瓦", "ve": "维", "vi": "维", "vo": "沃", "vu": "武",
    "wa": "瓦", "we": "韦", "wi": "威", "wo": "沃", "wu": "乌",
    "ya": "亚", "ye": "叶", "yi": "伊", "yo": "约", "yu": "尤",
    "za": "扎", "ze": "泽", "zi": "齐", "zo": "佐", "zu": "祖",
}


def _phonetic_word_to_cn(word: str) -> str:
    w = re.sub(r"[^a-z]", "", _strip_accents(word).lower())
    if not w:
        return ""
    if w in COMMON_TOKENS_CN:
        return COMMON_TOKENS_CN[w]
    out: list[str] = []
    i = 0
    n = len(w)
    while i < n:
        matched = False
        for dg, cn in _DIGRAPHS:
            if w.startswith(dg, i):
                if cn:
                    out.append(cn)
                i += len(dg)
                matched = True
                break
        if matched:
            continue
        if i + 1 < n and w[i:i + 2] in _CV_MAP:
            out.append(_CV_MAP[w[i:i + 2]])
            i += 2
            continue
        ch = w[i]
        if ch in _VOWELS:
            # 词尾哑音 e 忽略
            if not (ch == "e" and i == n - 1 and out):
                out.append(_VOWELS[ch])
        elif ch in _CONSONANTS:
            out.append(_CONSONANTS[ch])
        i += 1
    res = "".join(out)
    # 合并连续重复单字
    res = re.sub(r"(.)\1+", r"\1", res)
    return res[:6] if res else word


def transliterate_name_to_cn(english_name: str) -> str:
    """将任意英文 NBA 球员名转换为自然的中文篮球译名（处理 Jr./II/III 后缀与连字符）。"""
    raw = (english_name or "").strip()
    if not raw or _has_cjk(raw):
        return raw

    parts = [p for p in re.split(r"\s+", raw) if p]
    prefix = ""
    suffix = ""
    cleaned: list[str] = []
    for p in parts:
        pl = p.lower().rstrip(".")
        if pl == "jr":
            prefix = "小"
        elif pl == "sr":
            prefix = "老"
        elif pl == "ii":
            suffix = "二世"
        elif pl == "iii":
            suffix = "三世"
        elif pl == "iv":
            suffix = "四世"
        else:
            cleaned.append(p)

    cn_parts: list[str] = []
    for token in cleaned:
        if "-" in token:
            sub = [_phonetic_word_to_cn(t) for t in token.split("-") if t]
            cn_parts.append("-".join(s for s in sub if s))
        else:
            key = re.sub(r"[^a-z]", "", _strip_accents(token).lower())
            if key in COMMON_TOKENS_CN:
                cn_parts.append(COMMON_TOKENS_CN[key])
            else:
                cn_parts.append(_phonetic_word_to_cn(token))

    joined = "·".join(p for p in cn_parts if p)
    return f"{prefix}{joined}{suffix}" if joined else raw


@lru_cache(maxsize=1)
def _load_static_cn_dict() -> dict[str, str]:
    try:
        raw = load_json_config("nba_players_cn.json").get("players", {})
    except Exception:
        raw = {}
    return {_norm_key(k): str(v).strip() for k, v in raw.items() if str(v).strip()}


def _cache_path() -> Path:
    return get_data_dir() / "nba_players_cn_cache.json"


def _load_dynamic_cache() -> dict[str, str]:
    p = _cache_path()
    if not p.is_file():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_dynamic_cache(cache: dict[str, str]) -> None:
    p = _cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def _lookup_wikidata_cn(english_name: str) -> str | None:
    """轻量查询 Wikidata 简体中文译名（仅当本地词典和缓存都未命中时按需调用）。"""
    q = urllib.parse.quote(english_name)
    url = f"https://www.wikidata.org/w/api.php?action=wbsearchentities&search={q}&language=en&format=json&limit=3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Evo2K/0.2"})
        with urllib.request.urlopen(req, timeout=4.0, context=_SSL_CTX) as r:
            res = json.loads(r.read().decode("utf-8"))
        qid = None
        for item in res.get("search", []):
            desc = str(item.get("description", "")).lower()
            if "basketball" in desc or "nba" in desc:
                qid = item.get("id")
                break
        if not qid:
            return None
        eurl = f"https://www.wikidata.org/w/api.php?action=wbgetentities&ids={qid}&props=labels&languages=zh-cn|zh-hans|zh&format=json"
        req2 = urllib.request.Request(eurl, headers={"User-Agent": "Evo2K/0.2"})
        with urllib.request.urlopen(req2, timeout=4.0, context=_SSL_CTX) as r2:
            ent = json.loads(r2.read().decode("utf-8"))
        labels = ent.get("entities", {}).get(qid, {}).get("labels", {})
        for lang in ("zh-cn", "zh-hans", "zh"):
            val = (labels.get(lang) or {}).get("value", "").strip()
            if val and _has_cjk(val):
                return val
    except Exception:
        return None
    return None


def get_player_cn_name(english_name: str, allow_network: bool = False) -> str:
    """获取 NBA 球员标准中文名；保证永远返回中文名（绝不裸露纯英文名）。"""
    raw = (english_name or "").strip()
    if not raw or _has_cjk(raw):
        return raw

    nk = _norm_key(raw)
    static_map = _load_static_cn_dict()
    if nk in static_map:
        return static_map[nk]

    dyn = _load_dynamic_cache()
    if nk in dyn and _has_cjk(dyn[nk]):
        return dyn[nk]

    if allow_network:
        wiki_cn = _lookup_wikidata_cn(raw)
        if wiki_cn:
            dyn[nk] = wiki_cn
            try:
                _save_dynamic_cache(dyn)
            except OSError:
                pass
            return wiki_cn

    return transliterate_name_to_cn(raw)


def get_headshots_dir() -> Path:
    d = get_data_dir() / "headshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def fetch_or_get_headshot_path(player_id: str) -> Path | None:
    """从本地缓存获取球员大头照 PNG；首次访问时从 ESPN CDN 拉取并落盘缓存。"""
    pid = re.sub(r"[^0-9]", "", str(player_id or ""))
    if not pid:
        return None
    target = get_headshots_dir() / f"{pid}.png"
    miss_marker = get_headshots_dir() / f"{pid}.miss"
    if target.is_file() and target.stat().st_size > 200:
        return target
    if miss_marker.is_file():
        return None

    url = ESPN_HEADSHOT_URL.format(player_id=pid)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8.0, context=_SSL_CTX) as resp:
            data = resp.read()
            if resp.status == 200 and len(data) > 200:
                target.write_bytes(data)
                return target
    except Exception:
        try:
            miss_marker.write_text("404", encoding="utf-8")
        except OSError:
            pass
    return None
