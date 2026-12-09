# -*- coding: utf-8 -*-
"""
web/app.py
==========
Такси ТАП! Регион — сайт бөлүгү.

Түзүлүшү ТАП! сайтындай: башкы тилке → издөө сабы → категория
карточкалары → облус чиптери → жарыялар. Түстөрү такси: кара, сары.

Эмне кылат: базадагы АКТИВДҮҮ жарыяларды көрсөтөт. Жарыя жазуу
ботто калат — сайттан жазуу үчүн телефон ырастоо, спамдан коргоо,
сессия керек болмок.

Маалымат булагы — ошол эле PostgreSQL база. Сайт эч нерсе жазбайт,
өзгөртпөйт: окуп, көрсөтөт гана.

Беттер:
    /                        — багыттар (категория + облус чыпкасы)
    /?cat=to|from|local      — категория
    /?obl=Ош облусу          — облус боюнча чыпка
    /?q=Ош                   — издөө
    /route?from=&to=         — ошол багыттагы айдоочулар
"""

import os
import json      # v246
import re
import traceback
from functools import lru_cache          # v163: издөөнү тездетүү
from datetime import datetime, timedelta
from urllib.parse import quote
from flask import (Flask, render_template, request, make_response, redirect,
                   jsonify,
                   send_from_directory)

from core.db import db
from core import posts
from core import pickup
from core import webpost
from core import websession
from core import db as _db
from core import logic as _logic
from core.texts import render as tr_render
from core.texts import FREE_MODE, INVITE_GOAL   # v135

WEB_VERSION = "v197-tap"
print(f"🌐 web/app.py жүктөлдү. Версия = {WEB_VERSION}")

BOT_USERNAME = os.environ.get("BOT_USERNAME", "taxi_tap_region_bot")
WA_BOT_NUMBER = os.environ.get("WA_BOT_NUMBER", "996700034054")  # v196: жаңы бот номери
CHANNEL_LINK = os.environ.get("CHANNEL_LINK", "https://t.me/taxirobotbot")

app = Flask(__name__)
# v266: Карта/Онлайн — Railway'де MAP_ON=1 болсо гана көрүнөт
MAP_ON = os.environ.get("MAP_ON", "0").strip() == "1"
app.jinja_env.globals["map_on"] = MAP_ON

# Админ панелдин сессиясы үчүн. SECRET_KEY коюлбаса, ар бир кайра
# жүктөөдө жаңы ачкыч түзүлөт — админ кайра кирүүгө туура келет,
# бирок коопсуздук бузулбайт.
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
app.permanent_session_lifetime = timedelta(days=7)

# Кабарлардын таблицасы (жок болсо түзүлөт).
# Ката болсо толук жазабыз — логдон себебин так көрүү үчүн.
try:
    from core import push
    starter = getattr(push, "init", None) or getattr(push, "init_push_table", None)
    if starter:
        starter()
    else:
        print("[web] push модулунда init() жок — таблица түзүлгөн жок.")
except Exception as e:
    import traceback
    print("[web] push жүктөлгөн жок:", repr(e))
    traceback.print_exc()

# Админ панель — өзүнчө модулда, /admin дареги боюнча
try:
    from web.admin import bp as admin_bp
    app.register_blueprint(admin_bp)
except Exception as e:
    print("[web] админ панель жүктөлгөн жок:", e)


# ============ ИЗДӨӨНҮ ЖӨНӨКӨЙЛӨТҮҮ ============
# Колдонуучу «Жети Огуз», «жети-өгүз», «ЖЕТИӨГҮЗ» деп ар кандай
# жазат. Экөөнү тең бирдей эрежеден өткөрүп, анан салыштырабыз.

# Кыргызча өзгөчө тамгалар → жөнөкөй варианты.
# Көпчүлүк адамдын клавиатурасында ө, ү, ң жок.
_FOLD = str.maketrans({
    "ө": "о", "Ө": "о", "ү": "у", "Ү": "у",
    "ң": "н", "Ң": "н", "ё": "е", "Ё": "е",
    "һ": "х", "Һ": "х",
})

# Аталыштын куйругу — издөөдө маани бербейт
_TAILS = re.compile(
    r"\s*(шаары|шаар|району|район|облусу|облус|айылы|айыл|"
    r"город|городе|район[аеу]?|область|области)\s*", re.I)


def norm(s):
    """Издөө үчүн текстти бирдей түргө келтирет.

        «Жети-Өгүз району» → «жетиогуз»
        «жети огуз»        → «жетиогуз»
        «ЖЕТИӨГҮЗ»         → «жетиогуз»
    """
    if not s:
        return ""
    s = str(s).lower().translate(_FOLD)
    s = _TAILS.sub(" ", s)
    # тамга менен сандан башкасын алып салабыз (дефис, боштук, чекит)
    return "".join(ch for ch in s if ch.isalnum())


def _close(a, b, max_diff=1):
    """Эки сөз бири-бирине жакынбы? (тамга ката кечирүү)

    «бишкик» → «бишкек» табылсын үчүн. Бир тамга айырма кечирилет,
    узун сөздөрдө экөө.
    """
    if not a or not b:
        return False
    if abs(len(a) - len(b)) > max_diff:
        return False
    # Levenshtein — кыска сөздөр үчүн жөнөкөй эсеп жетиштүү
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= max_diff


# ============ АКЫЛДУУ ИЗДӨӨ (v163) ============
# Адам издөө сабына эмне жазат? Башкача айтканда: «Ошко такси»,
# «из Бишкека в Ош», «bishkek naryn», «Пржевальск», «Бшкек».
# Ушунун баарын түшүнүшүбүз керек.

# ---- Латын тамгасы → кириллица ----
# Кыргызча тергичи жок телефондон «bishkek» деп жазганда да
# табылсын. Эки тамгалуу айкалыштар АЛГАЧ алмашат — болбосо
# «sh» деген «сх» болуп калат.
_LAT_PAIRS = [("shch", "ш"), ("sch", "ш"), ("sh", "ш"), ("ch", "ч"),
              ("zh", "ж"), ("kh", "х"), ("gh", "г"), ("ts", "ц"),
              ("yu", "ю"), ("ya", "я"), ("yo", "е"), ("ph", "ф"),
              ("ee", "и"), ("oo", "у")]

_LAT_ONE = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф",
    "g": "г", "h": "х", "i": "и", "j": "ж", "k": "к", "l": "л",
    "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс",
    "y": "ы", "z": "з", "ö": "о", "ü": "у", "ä": "а", "ğ": "г",
})

_HAS_LAT = re.compile(r"[a-zöüäğ]")

# Латынча жазылган куйруктар: «naryn shaary», «aksy rayon».
# Кириллицага которулганда «шары», «раыон» болуп, издөөнү бузат.
_LAT_TAIL = re.compile(
    r"^(shaary?|shaarynda|rayon[ua]?|raion|oblus[u]?|oblast[i]?|gorod)$")


def _translit(w):
    """Латынча жазылган сөздү кириллицага которот."""
    if not _HAS_LAT.search(w):
        return w
    for a, b in _LAT_PAIRS:
        w = w.replace(a, b)
    return w.translate(_LAT_ONE)


# ---- Эски жана элдик аттар ----
# Сол жагы — издөөнүн түрүнө келтирилген сөз, оң жагы — ошол эле
# түрдөгү азыркы аталыш. Улгайган жана орусча сүйлөгөн адамдар
# ушул аттар менен издейт.
#
# Эки жагы тең бирдей эрежеден өткөн: ө→о, ү→у, ң→н; «ь», «ъ»
# алынган; кайталанган тамга бирге түшкөн («майлуусуу» → «майлусу»).
_ALIASES = {
    "фрунзе": "бишкек",
    "пржевалск": "каракол",
    "рыбаче": "балыкчы",
    "токмак": "токмок",
    "узген": "озгон",
    "жалалабат": "жалалабад",
    "исыкул": "ысыкол",
    "ысыкул": "ысыкол",
    "исикул": "ысыкол",
    "майлисай": "майлусу",
    "майлысай": "майлусу",
    "кызылкия": "кызылкыя",
    "ленинпол": "бакайата",
}

# ---- Жер атына тиешеси жок сөздөр ----
# Булар сурамда жолуксо, этибарга алынбайт — бирок издөөнү да
# бузбайт. «Ошко такси керек» дегенде «Ош» гана мааниге ээ.
_STOP = {
    "из", "в", "во", "до", "от", "на", "и", "или", "по", "с", "к",
    "за", "у", "the", "to", "from", "for", "taxi",
    "менен", "жана", "чейин", "дейин", "бара", "бараткан", "баратат",
    "кайткан", "кайтат", "кетип", "керек", "бар", "жок", "бугун",
    "эртен", "сапар", "жол", "жолу", "такси", "машина", "унаа",
    "айдоочу", "жургунчу", "жарыя", "издейм", "издо", "ищу", "нужно",
}


def _loose(s):
    """Кайталанган тамганы бирге түшүрөт: «бишкеек» → «бишкек»."""
    return re.sub(r"(.)\1+", r"\1", s or "")


@lru_cache(maxsize=512)
def _qwords(q):
    """Сурамды өз-өзүнчө текшериле турган сөздөргө бөлөт.

    «из Бишкека в Ош»  → ("бишкека", "ош")
    «bishkek naryn»    → ("бишкек", "нарын")
    «Пржевальск»       → ("каракол",)
    «Иссык-Куль»       → ("ысыкол",)
    """
    if not q:
        return ()
    s = str(q).lower().translate(_FOLD)
    # «Джалал-Абад» деген орусча жазылыш — кыргызча «Жалал-Абад».
    # Жумшак жана катуу белги издөөдө эч нерсе чечпейт.
    s = s.replace("дж", "ж").replace("ь", "").replace("ъ", "")
    s = _TAILS.sub(" ", s)

    out = []
    for part in re.split(r"[^0-9a-zа-яёөүңöüäğ]+", s):
        if not part or _LAT_TAIL.match(part):
            continue
        # Которулгандан кийин кириллица куйругу чыгышы мүмкүн
        w = _TAILS.sub("", _translit(part))
        w = _loose(w)
        w = "".join(ch for ch in w if ch.isalnum())
        if len(w) < 2:          # бир тамга эч нерсе тактабайт
            continue
        out.append(w)

    # Эки бөлүк болуп жазылган эски ат: «Иссык-Куль», «Майли-Сай».
    # Бириктирип бир жолу текшеребиз.
    if out:
        joined = _ALIASES.get(_loose("".join(out)))
        if joined:
            return (joined,)
    return tuple(_ALIASES.get(w, w) for w in out)


def _word_hits(w, n):
    """Бир сөз бир аталышка туура келеби?

    Үч деңгээл:
      1. ичинде барбы      — «биш» → «бишкек»
      2. башталабы         — «ошко», «бишкектен» (жөндөмө мүчөсү)
      3. тамга катасы барбы — «бшкек» → «бишкек»
    """
    if len(w) < 2 or not n:
        return False
    if w in n:
        return True
    if w.startswith(n):
        return True
    if len(w) >= 4 and _close(w, n, 2 if len(w) > 6 else 1):
        return True
    return False


@lru_cache(maxsize=8192)
def _matches_key(q, joined):
    """Чыныгы салыштыруу.

    Жыйынтыгы эстелип калат. Бул маанилүү: бир бет курулганда
    чиптердин сандарын эсептөө үчүн бул текшерүү ОН МИҢДЕГЕН жолу
    чакырылат. Аталышты тазалоо да ушул жерде — кэш тийгенде ал
    такыр аткарылбайт.
    """
    words = _qwords(q)
    if not words:
        return True
    names = [_loose(norm(x)) for x in joined.split("\x00") if x]
    names = [n for n in names if n]
    if not names:
        return False

    hits = 0
    for w in words:
        if any(_word_hits(w, n) for n in names):
            hits += 1
        elif w in _STOP:
            # «такси», «керек», «из» — жер аты эмес, этибарга албайбыз
            continue
        else:
            # Жер атына окшош сөз бул багыттан табылбады.
            # «бишкек ош» деген сурам Бишкек → Нарынды чыгарбашы керек.
            return False
    return hits > 0


def _matches(q, *fields):
    """Сурам ушул багытка туура келеби?

    Сурам сөзгө бөлүнөт. Ар бир сөз «кайдан» же «кайда» дегендин
    бирине туура келиши керек — ошондуктан «бишкек ош» деп жазса,
    Бишкек ↔ Ош багыты табылат.
    """
    if not q:
        return True
    return _matches_key(q, "\x00".join(str(f or "") for f in fields))


# ============ ШААР → ОБЛУС ТАБЛИЦАСЫ ============
# core/geo.py'деги эки сөздүктөн бир жолу курулат: шаардын атынан
# облусун табуу үчүн. Ошондо бетте «Ош облусу · 5» деген чиптерди
# көрсөтө алабыз.

def _build_city_oblast():
    table = {}
    try:
        from core.geo import REGIONS, DISTRICTS
        for oblast, cities in REGIONS.items():
            for c in cities:
                table[c] = oblast
        for oblast, cities in DISTRICTS.items():
            for c in cities:
                table.setdefault(c, oblast)
    except Exception as e:
        print("[web] geo жүктөө катасы:", e)
    return table


CITY_OBLAST = _build_city_oblast()

# v268: эски/кыска аттар. Жалал-Абад шаарынын жаңы аты — Манас шаары.
for _c, _o in {"Жалал-Абад": "Жалал-Абад облусу",
               "Жалал-Абад шаары": "Жалал-Абад облусу",
               "Ош": "Ош шаары",
               "Кара-Балта": "Чүй облусу"}.items():
    CITY_OBLAST.setdefault(_c, _o)

CITY_KEY_ALIAS = {"жалалабад": "манас"}      # v268: эски ат → жаңы ат


def _ck(name):
    """v268: шаардын ачкычы, эски аттар жаңысына айланат."""
    k = norm(name)
    return CITY_KEY_ALIAS.get(k, k)


def _all_oblasts():
    """Кыргызстандын бардык облустарынын туруктуу тизмеси.

    Чиптер ар дайым толук көрүнүшү үчүн керек: жарыясы жок облус да
    «0» менен турат. Ошондо колдонуучу тизменин өзгөрүп кетишинен
    чаташпайт — чиптер жоголуп-пайда болбойт.
    """
    names = []
    try:
        from core.geo import REGIONS, DISTRICTS
        for o in list(REGIONS.keys()) + list(DISTRICTS.keys()):
            if o not in names:
                names.append(o)
    except Exception as e:
        print("[web] облустардын тизмеси катасы:", e)
    return names


ALL_OBLASTS = _all_oblasts()


def city_key(s):
    """Тизмеде бир жер эки жолу чыкпашы үчүн жалпы ачкыч.

    «Лейлек (Раззаков)» жана «Лейлек району»  → лейлек
    «Сүлүктү» жана «Сүлүктү шаары»            → сулукту
    Кашаанын ичи, куйругу («шаары/району») жана кайталанган
    тыбыштар («уу» → «у») эске алынбайт.
    """
    s = re.sub(r"\(.*?\)", " ", str(s or ""))
    return re.sub(r"(.)\1+", r"\1", norm(s))


def _all_cities():
    """Ар бир облустун шаар/райондорунун тизмеси.

    МААНИЛҮҮ: geo.py'де бир эле жер эки башка жазылат —
    REGIONS ичинде «Аксы», DISTRICTS ичинде «Аксы району».
    Тизмеде экөө тең турса, колдонуучу чаташат. Ошондуктан
    аларды БИРИКТИРЕБИЗ: жалпы ачкыч (norm) боюнча топтоп,
    эң толук аталышын көрсөтөбүз.

    Кайтарат: {облус: [(ачкыч, көрсөтүлүүчү ат), ...]}
    """
    table = {}
    try:
        from core.geo import REGIONS, DISTRICTS
        for src_map in (REGIONS, DISTRICTS):
            for oblast, cities in src_map.items():
                bucket = table.setdefault(oblast, {})
                for c in cities:
                    key = city_key(c)
                    if not key:
                        continue
                    # Эң толук аталышты калтырабыз: «Аксы району»
                    # «Аксы» дегенден түшүнүктүү
                    if key not in bucket or len(c) > len(bucket[key]):
                        bucket[key] = c
    except Exception as e:
        print("[web] шаарлардын тизмеси катасы:", e)

    table.setdefault("Бишкек", {norm("Бишкек"): "Бишкек"})
    return {o: sorted(d.items(), key=lambda kv: kv[1])
            for o, d in table.items()}


ALL_CITIES = _all_cities()

# Бишкек тизменин башында турсун — эң көп колдонулган жер
OBLAST_LIST = ["Бишкек"] + [o for o in ALL_OBLASTS if o != "Бишкек"]


def _obl_of(city):
    """Шаардын облусу. Бишкек өзүнчө турат."""
    if city == "Бишкек":
        return "Бишкек"
    return CITY_OBLAST.get(city) or "Башка"


def _oblast_of(row):
    """Багыттын облусу — Бишкек эмес шаардын облусу."""
    frm, to = row["from_city"], row["to_city"]
    city = to if frm == "Бишкек" else frm
    return CITY_OBLAST.get(city) or CITY_OBLAST.get(to) or "Башка"


# ============ ЖАРДАМЧЫЛАР ============

def _lang():
    q = request.args.get("lang")
    if q in ("ky", "ru"):
        return q
    return request.cookies.get("lang", "ky")


def _t(ky, ru):
    return ru if _lang() == "ru" else ky


# Кыска атоо — index() ичинде көп колдонулат
t_ = _t


def _v(x):
    """Базадагы кыргызча маанини керек болсо орусчага которот."""
    if x is None:
        return ""
    if _lang() != "ru":
        return str(x)
    return tr_render(str(x), "ru")


def _digits(phone):
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if d.startswith("0") and len(d) == 10:
        d = "996" + d[1:]
    return d


def driver_routes(role="driver"):
    """Активдүү жарыялары бар багыттар жана алардын саны.

    v166: мурда айдоочулар гана эсептелчү, ошондуктан жүргүнчүнүн
    жарыясы сайтта эч жерде көрүнчү эмес. Эми рол берилет — бир эле
    жол менен эки тизме тең чыгат.

    Аты мурдагыдай калды: аны чакырган жерлер көп, ал эми демейки
    мааниси ошол эле «айдоочу».
    """
    role = "passenger" if role == "passenger" else "driver"
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT from_city, to_city, COUNT(*) AS n
                FROM posts
                WHERE role = %s AND active = 1 AND """ + posts.ROUTE_OK + """
                GROUP BY from_city, to_city
                ORDER BY n DESC, from_city
            """, (role,))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print("[web] багыттарды алуу катасы:", e)
        return []


def role_counts():
    """Эки ролдо канча активдүү жарыя бар — бир сурам менен.

    Которгучтагы сандар ушундан чыгат: адам басардан мурун ал
    жакта бир нерсе бар-жогун көрөт.
    """
    out = {"driver": 0, "passenger": 0}
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT role, COUNT(*) AS n FROM posts "
                        "WHERE active = 1 AND " + posts.ROUTE_OK +    # v230
                        " GROUP BY role")
            for r in cur.fetchall():
                if r.get("role") in out:
                    out[r["role"]] = r["n"]
    except Exception as e:
        print("[web] рол сандары катасы:", e)
    return out


# ============ ✈️ АЭРОПОРТ (v149) ============
# Аэропорт багыттары өзүнчө бөлүмгө чыгат. Коддор: manas_to,
# manas_from, osh_to, osh_from — чиптер ушулар менен чыпкалайт.

AIR_CODES = {"manas": "Манас аэропорту", "osh": "Ош аэропорту"}


def _is_air(city):
    return "аэропорт" in str(city or "").lower()


def _air_key(r):
    """Багыттын аэропорт бөлүмүндөгү ачкычы. Аэропорт эмес болсо — бош."""
    for code, name in AIR_CODES.items():
        if r["to_city"] == name:
            return code + "_to"
        if r["from_city"] == name:
            return code + "_from"
    return ""


def _category_of(r):
    # v149: аэропорт эң биринчи текшерилет — «Бишкек ➡️ Манас
    # аэропорту» деген багыт «Бишкектен кайткандар» эмес, аэропорт.
    if _is_air(r["from_city"]) or _is_air(r["to_city"]):
        return "air"
    if r["to_city"] == "Бишкек":
        return "to"
    if r["from_city"] == "Бишкек":
        return "from"
    return "local"


def _ago(ts, lang="ky"):
    """«2 саат мурун» деген кыска жазуу.

    Базада created_at TIMESTAMP болуп турат. Убакыт өтпөсө «азыр эле».
    """
    if not ts:
        return ""
    try:
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        secs = (datetime.now() - ts).total_seconds()
    except Exception:
        return ""
    if secs < 60:
        return "азыр эле" if lang != "ru" else "только что"
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins} мүнөт мурун" if lang != "ru" else f"{mins} мин. назад"
    hours = mins // 60
    if hours < 24:
        return f"{hours} саат мурун" if lang != "ru" else f"{hours} ч. назад"
    days = hours // 24
    return f"{days} күн мурун" if lang != "ru" else f"{days} дн. назад"


def _mask_phone(d):
    """«996777773125» → «+996 777 *** 125»."""
    if not d:
        return ""
    if len(d) == 12 and d.startswith("996"):
        return f"+996 {d[3:6]} *** {d[-3:]}"
    return "+" + d[:4] + " *** " + d[-2:]


# ── Карточка: калган мөөнөт жана «Бүгүн/Эртең»ди кайра эсептөө ──────
_MONTHS_KY = ["январь", "февраль", "март", "апрель", "май", "июнь",
              "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
_MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
_DAY_WORDS = {-1: ("Кечээ", "Вчера"), 0: ("Бүгүн", "Сегодня"),
              1: ("Эртең", "Завтра"), 2: ("Бүрсүгүнү", "Послезавтра")}
_DATE_RE = re.compile(r"^\s*(Бүгүн|Эртең)\s*·\s*(\d{1,2})-([^\s·]+)\s*$")
_BISHKEK = timedelta(hours=6)          # Кыргызстан: UTC+6, жайкы убакыт жок


def _as_dt(ts):
    if isinstance(ts, str):
        return datetime.fromisoformat(ts)
    return ts


def _left(ts, lang="ky"):
    """«⏳ 2 саат калды» — жарыя канча убакыттан кийин өчөт."""
    try:
        ts = _as_dt(ts)
        hours = getattr(posts, "POST_LIFETIME_HOURS", 24)
        secs = (ts + timedelta(hours=hours) - datetime.now()).total_seconds()
    except Exception:
        return ""
    ru = lang == "ru"
    if secs <= 0:
        return "⏳ скоро удалится" if ru else "⏳ жакында өчөт"
    mins = int(secs // 60)
    if mins < 60:
        mins = max(mins, 1)
        return f"⏳ осталось {mins} мин." if ru else f"⏳ {mins} мүнөт калды"
    h = mins // 60
    return f"⏳ осталось {h} ч." if ru else f"⏳ {h} саат калды"


def _date_label(text, created, lang="ky"):
    """«Бүгүн · 20-сентябрь» → бүгүнкү күнгө карата кайра эсептелет.

    Жарыя берилгенде «Бүгүн» деп жазылат да, эртеси да «Бүгүн» бойдон
    калчу. Эми жол жүрүүчү күн менен бүгүнкү күндүн айырмасы саналат.
    Туура келбеген текст (кол менен жазылган ж.б.) мурункудай көрсөтүлөт.
    """
    m = _DATE_RE.match(str(text or ""))
    if not m or m.group(3) not in _MONTHS_KY:
        return None
    try:
        day, month = int(m.group(2)), _MONTHS_KY.index(m.group(3)) + 1
        made = (_as_dt(created) + _BISHKEK).date()
        trip = made.replace(month=month, day=day)
        if (trip - made).days < -300:          # декабрда берилген январь сапары
            trip = trip.replace(year=trip.year + 1)
        today = (datetime.utcnow() + _BISHKEK).date()
    except Exception:
        return None
    diff = (trip - today).days
    ru = lang == "ru"
    word = _DAY_WORDS.get(diff, (None, None))[1 if ru else 0]
    date = f"{day} {_MONTHS_RU[month - 1]}" if ru else f"{day}-{_MONTHS_KY[month - 1]}"
    return f"{word} · {date}" if word else date


def _card(p):
    d = _digits(p.get("phone"))
    lang = _lang()
    return {
        "id": p.get("id"),
        "photo": bool(p.get("photo_id") or p.get("photo_url")),
        "ago": _ago(p.get("created_at"), lang),
        "left": _left(p.get("created_at"), lang),
        "views": p.get("views") or 0,
        "name": p.get("name") or "",
        "car": p.get("car") or "",
        "date": (_date_label(p.get("date_text"), p.get("created_at"), lang)
                 or _v(p.get("date_text"))),
        "time": _v(p.get("time_text")),
        "seats": p.get("seats") or "",
        # v166: жүргүнчүнүн талаалары — мурда карточкага чыкпай турган
        "people": p.get("people_count") or "",
        "bag": p.get("baggage") or "",
        "price": _v(p.get("price")),
        "comment": p.get("comment") or "",
        "is_vip": bool(p.get("is_vip")),
        # Номердин өзү HTML'ге чыкпайт — /phone/<id> аркылуу гана.
        "has_phone": bool(d),
        "now": _is_now(p),                 # v252: «Азыр жөнөйт» белгиси
        "phone_mask": _mask_phone(d),
    }


def _lang_url(target):
    """Учурдагы бетти башка тилде ачуучу шилтеме.

    Чыпкалар (cat, obl, q) сакталып калат — тил алмашканда
    колдонуучу баштан баштабашы үчүн.
    """
    args = {k: v for k, v in request.args.items() if k != "lang"}
    args["lang"] = target
    qs = "&".join(f"{k}={quote(str(v))}" for k, v in args.items())
    return f"{request.path}?{qs}"


def _base_ctx():
    # v135: дос чакыруу шилтемелери ар бир бетте керек болот
    _me = current_account()
    _aid = (_me or {}).get("account_id") or 0
    _lg = _lang()
    _root = request.url_root.rstrip("/").replace("http://", "https://")
    # Досуңуз баса турган шилтеме: ботко кирет, бонус эсептелет,
    # андан соң бот аны сайтка жөнөтөт.
    _tg_ref = f"https://t.me/{BOT_USERNAME}?start=ref{_aid}"
    _wa_ref = f"{_root}/wa?text=REF{_aid}"
    _head = ("«Такси ТАП! Регион» — водители и пассажиры по всему "
             "Кыргызстану." if _lg == "ru" else
             "«Такси ТАП! Регион» — Кыргызстан боюнча айдоочулар менен "
             "жүргүнчүлөр.")
    return {
        "lang": _lg,
        "lang_ky_url": _lang_url("ky"),
        "lang_ru_url": _lang_url("ru"),
        "t": _t,
        "bot_url": f"https://t.me/{BOT_USERNAME}?start=home",
        "help_url": f"https://t.me/{BOT_USERNAME}?start=home",
        "wa_bot_url": f"/wa?text=/start",
        "channel_url": CHANNEL_LINK,
        "me": _me,
        "nav_ava": _ava_version_cached(_aid) if _aid else 0,   # v289
        # ---- v135: акысыз режим жана дос чакыруу ----
        "free_mode": FREE_MODE,
        "invite_goal": INVITE_GOAL,
        "refs": (_me or {}).get("ref_count") or 0,
        "ref_link": _tg_ref,
        "ref_link_wa": _wa_ref,
        "share_tg": ("https://t.me/share/url?url=" + quote(_tg_ref)
                     + "&text=" + quote(_head)),
        "share_wa": ("https://wa.me/?text="
                     + quote(_head + "\n" + _wa_ref)),
        # «Жарыя берүү» бетинен ботко ТҮЗ кирүү — ролу менен кошо.
        # Telegram start-параметрди өзү берет, WhatsApp'та кабар
        # талаасына даяр текст коюлат.
        "tg_post_driver": f"https://t.me/{BOT_USERNAME}?start=postd",
        "tg_post_passenger": f"https://t.me/{BOT_USERNAME}?start=postp",
        "wa_post_driver": (f"/wa"
                           f"?text={quote('Жарыя берем: айдоочу')}"),
        "wa_post_passenger": (f"/wa"
                              f"?text={quote('Жарыя берем: жүргүнчү')}"),
        # «Кабинет» бетинен ботко төлөм бөлүмүнө түз кирүү
        "tg_myposts": f"https://t.me/{BOT_USERNAME}?start=myposts",
        "wa_myposts": (f"/wa"
                       f"?text={quote('Менин жарыяларым')}"),
        "tg_balance": f"https://t.me/{BOT_USERNAME}?start=balance",
        "wa_balance": (f"/wa"
                       f"?text={quote('Менин балансым')}"),
        "tg_pay": f"https://t.me/{BOT_USERNAME}?start=pay",
        "wa_pay": (f"/wa"
                   f"?text={quote('Төлөм төлөймүн')}"),
    }


def _with_lang(resp):
    q = request.args.get("lang")
    if q in ("ky", "ru"):
        resp.set_cookie("lang", q, max_age=365 * 24 * 3600)
    return resp


# v156: жеке беттер ар дайым жаңы болушу керек — аларда
# колдонуучунун өз маалыматы турат.
FRESH_ONLY = ("/me", "/myposts", "/balance", "/invite", "/pay",
              "/login", "/logout", "/whoami", "/post", "/pickup",
              "/admin")


@app.after_request
def _no_cache(resp):
    """Кеш эрежеси.

    Жеке беттер — эч качан сакталбайт.

    Коомдук беттер (башкы бет, багыт, жардам, кабарлар) — 8 секунд
    сакталат. Бул эки нерсеге керек: баскычка манжа тийгенде бетти
    алдын ала сурап коё алабыз, жана «Артка» баскычы кайра жүктөбөй,
    дароо ачылат. 8 секунд — жарыя 24 саат жашаганда билинбейт.
    """
    if resp.mimetype != "text/html":
        return resp
    if resp.status_code != 200 or request.path.startswith(FRESH_ONLY):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    else:
        resp.headers["Cache-Control"] = "private, max-age=8"
    return resp


# ============ v195: gzip кысуу ============
import gzip as _gzip

GZIP_TYPES = ("text/html", "application/json", "text/css",
              "application/javascript", "text/javascript",
              "image/svg+xml", "application/manifest+json")


@app.after_request
def _gzip_resp(resp):
    """Жоопту gzip менен кысат — бет телефонго тезирээк жетет.

    Кысылбайт: сүрөт/статикалык файл (direct_passthrough), агым,
    мурда кысылган, 1 КБ'тан кичине жооп, 2xx'тен башка статус,
    же браузер gzip колдобосо. Ката чыкса — жооп кысылбай кетет.
    """
    try:
        if (not 200 <= resp.status_code < 300
                or resp.direct_passthrough or resp.is_streamed
                or "Content-Encoding" in resp.headers
                or resp.mimetype not in GZIP_TYPES
                or "gzip" not in (request.headers.get("Accept-Encoding")
                                  or "").lower()):
            return resp
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        z = _gzip.compress(data, compresslevel=6)
        resp.set_data(z)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(z))
        v = resp.headers.get("Vary")
        if not v:
            resp.headers["Vary"] = "Accept-Encoding"
        elif "accept-encoding" not in v.lower():
            resp.headers["Vary"] = v + ", Accept-Encoding"
    except Exception as e:
        print("[web] gzip:", e)
    return resp


# ============ БЕТТЕР ============

def _row_ok(r, cat, obl, fo, fc, to, tc, q, city="", air=""):
    """Багыт ушул чыпкалардын баарына дал келеби?"""
    if cat != "all" and r["cat"] != cat:
        return False
    if air and r.get("air") != air:          # v149
        return False
    if obl and r["obl"] != obl:
        return False
    if fo and r["fo"] != fo:
        return False
    if fc and norm(r["from_city"]) != fc:
        return False
    if to and r["to"] != to:
        return False
    if tc and norm(r["to_city"]) != tc:
        return False
    if city and city not in (_ck(r["from_city"]), _ck(r["to_city"])):   # v268
        return False
    if q and not _matches(q, r["from_city"], r["to_city"]):
        return False
    return True


@app.route("/")
def index():
    cat = request.args.get("cat") or "all"
    if cat not in ("all", "to", "from"):      # v230: local/air алынды
        cat = "all"
    obl = (request.args.get("obl") or "").strip()
    if obl.startswith("Бишкек"):      # v269: эски шилтеме болсо — баары
        obl = ""
    q = (request.args.get("q") or "").strip()
    city = (request.args.get("city") or "").strip()
    air = (request.args.get("air") or "").strip()      # v149
    # v166: кимдин жарыяларын көрсөтөбүз. Демейки — айдоочулар,
    # анткени сайтка келгендердин көпчүлүгү жол издеген жүргүнчүлөр.
    role = ("passenger" if request.args.get("role") == "passenger"
            else "driver")
    # Кеңейтилген чыпка: кайдан → кайда
    f_obl = (request.args.get("fobl") or "").strip()
    f_city = (request.args.get("fcity") or "").strip()
    t_obl = (request.args.get("tobl") or "").strip()
    t_city = (request.args.get("tcity") or "").strip()

    # Кеңири издөө «Район/шаар аралык» бөлүмүндө гана иштейт.
    # Бишкек багыттарында маршруттун бир жагы ансыз да белгилүү,
    # ошондуктан «кайдан → кайда» тандоосу керексиз. Категория
    # алмашканда чыпкалар тазаланат — жашырынып туруп иштебеши үчүн.
    show_filter = cat == "local"
    if not show_filter:
        f_obl = f_city = t_obl = t_city = ""
    if cat != "air":          # v149: бөлүмдөн чыкканда тазаланат
        air = ""

    rows = driver_routes(role)                         # v166
    for r in rows:
        r["cat"] = _category_of(r)
        r["obl"] = _oblast_of(r)
        r["fo"] = _obl_of(r["from_city"])
        r["to"] = _obl_of(r["to_city"])
        r["air"] = _air_key(r)                         # v149

    # Облус алмашса, ичиндеги шаар тандоосу күчүн жоготот.
    # f_city — «ачкыч» (мис. «аксы»), ошондуктан облустун
    # тизмесинде бар-жогун ачкыч боюнча текшеребиз.
    def _in_oblast(key, oblast):
        return any(k == key for k, _ in ALL_CITIES.get(oblast, []))

    if f_city and f_obl and not _in_oblast(f_city, f_obl):
        f_city = ""
    if t_city and t_obl and not _in_oblast(t_city, t_obl):
        t_city = ""

    def cnt(**over):
        """Ушул чыпка коюлса, канча жарыя калат?

        Тизмелердеги сандар ушундан чыгат — адам бош жыйынтыкка
        чейин барбашы үчүн.
        """
        st = dict(cat=cat, obl=obl, fo=f_obl, fc=f_city,
                  to=t_obl, tc=t_city, q=q, city=city, air=air)
        st.update(over)
        return sum(r["n"] for r in rows if _row_ok(r, **st))

    # ---- Тизмелерди курабыз ----
    fo_opts = [("", t_("Бүт Кыргызстан", "Весь Кыргызстан"), cnt(fo="", fc=""))]
    for o in OBLAST_LIST:
        fo_opts.append((o, o, cnt(fo=o, fc="")))

    fc_opts = []
    if f_obl:
        fc_opts.append(("", t_("Бүт облус", "Вся область"), cnt(fc="")))
        for key, label in ALL_CITIES.get(f_obl, []):
            fc_opts.append((key, label, cnt(fc=key)))

    to_opts = [("", t_("Бүт Кыргызстан", "Весь Кыргызстан"), cnt(to="", tc=""))]
    for o in OBLAST_LIST:
        to_opts.append((o, o, cnt(to=o, tc="")))

    tc_opts = []
    if t_obl:
        tc_opts.append(("", t_("Бүт облус", "Вся область"), cnt(tc="")))
        for key, label in ALL_CITIES.get(t_obl, []):
            tc_opts.append((key, label, cnt(tc=key)))

    # Категориялардын саны — карточкалар да чыпкаларды эске алат
    cat_counts = {k: cnt(cat=k, obl="", city="")    # v288: облус тандалса да жалпы сан
                  for k in ("all", "to", "from", "local", "air")}

    # Облус чиптери — БАРДЫГЫ ар дайым көрүнөт, жарыясы жок болсо «0».
    obl_counts = {name: cnt(obl=name, city="") for name in ALL_OBLASTS
                  if not name.startswith("Бишкек")}      # v269: Бишкек чипи жок
    oblasts = sorted(obl_counts.items(), key=lambda kv: (-kv[1], kv[0]))

    # v149: аэропорт бөлүмүндө облус чиптеринин ордуна багыт чиптери
    air_chips = []
    if cat == "air":
        oblasts = []
        # v150: эки мамычага тизилет — сол жак Манас, оң жак Ош.
        # Тор катар-катар толгондуктан тартиби: үстүңкү эки чип,
        # андан кийин астыңкы эки чип.
        # v151: аэропорттун аты тырмакчага алынат — чиптин
        # кайсы жерге тиешелүү экени бир көргөндө түшүнүктүү болсун
        air_chips = [
            ("manas_to", "✈️ " + t_("Аэропорт «Манаска» бараткандар",
                                    "В аэропорт «Манас»"),
             cnt(air="manas_to")),
            ("osh_to", "✈️ " + t_("Аэропорт «Ошко» бараткандар",
                                  "В аэропорт «Ош»"),
             cnt(air="osh_to")),
            ("manas_from", "🛬 " + t_("Аэропорт «Манастан» кайткандар",
                                      "Из аэропорта «Манас»"),
             cnt(air="manas_from")),
            ("osh_from", "🛬 " + t_("Аэропорт «Оштон» кайткандар",
                                    "Из аэропорта «Ош»"),
             cnt(air="osh_from")),
        ]
    districts = []
    # v267: облус тандалса — анын район/шаарлары (бардык бөлүмдөрдө)
    if cat == "local" or (obl and cat != "air"):
        src = ALL_CITIES.get(obl, []) if obl else [p for v in ALL_CITIES.values() for p in v]
        seen = set()
        for key, label in src:
            if key in seen:
                continue
            seen.add(key)
            c = cnt(city=key)
            if obl or c:
                districts.append((key, label, c))
        # тизмеде жок, бирок жарыяда бар шаарлар (мис. «Жалал-Абад»)
        if obl:
            for r in rows:
                if r.get("obl") != obl:
                    continue
                nm = r["to_city"] if r["from_city"] == "Бишкек" else r["from_city"]
                key = _ck(nm)                          # v268
                if not key or key in seen:
                    continue
                seen.add(key)
                districts.append((key, nm, cnt(city=key)))
            # жарыясы бар жерлер биринчи
            districts.sort(key=lambda d: -d[2])
            # v271: бир гана жер болсо (мис. «Ош шаары») — тандоонун кереги жок
            if len(districts) <= 1:
                districts = []

    # Акыркы тизме — бардык чыпкалар кошо
    sel = [r for r in rows
           if _row_ok(r, cat, obl, f_obl, f_city, t_obl, t_city, q,
                      city=city, air=air)]

    # Издөө боюнча эч нерсе табылбаса — жакын аталыштарды сунуштайбыз
    suggest = []
    if q and not sel:
        # v163: сунуштар да сөзгө бөлүнүп изделет — латынча жазса
        # да, эски ат менен издесе да жакын жерлер табылсын.
        # ЭСКЕРТҮҮ: мурда бул циклдин өзгөрмөсү да `city` деп аталып,
        # жогорудагы чыпканын маанисин жок кылып жиберчү. Ошондон
        # эч нерсе табылбаганда беттеги шилтемелер бузулчу.
        qws = _qwords(q)
        seen = set()
        for r in rows:
            for cname in (r["from_city"], r["to_city"]):
                nc = _loose(norm(cname))
                if cname in seen or not nc:
                    continue
                if any(_word_hits(w, nc) or nc.startswith(w[:3])
                       for w in qws if len(w) >= 3):
                    seen.add(cname)
                    suggest.append(cname)
        suggest = suggest[:6]

    # Чыпкалардын бирөө коюлганбы? (шаблондо «тазалоо» баскычы үчүн)
    has_filter = bool(obl or f_obl or f_city or t_obl or t_city or q)
    # Блоктун ИЧИНДЕГИ чыпкалар гана. Облус чиби менен издөө сабы
    # блоктон тышкары турат, ошондуктан аларды санабайбыз — болбосо
    # чип басылганда блок бекеринен ачылып калат.
    filter_n = sum(1 for v in (f_obl, f_city, t_obl, t_city) if v)

    # Блок ачык турабы? Ар дайым ЖАБЫК — колдонуучу өзү басканда гана
    # ачылат. Ичиндеги тизмени тандаганда форма «flt=1» белгисин
    # жиберет, ошондуктан иштеп жатканда жабылып калбайт.
    # Карточка, чип же издөө — баары жабык калтырат.
    box_open = request.args.get("flt") == "1"

    def link(**over):
        """Учурдагы чыпкаларды сактап, бирөөнү гана алмаштырган шилтеме."""
        st = {"cat": cat, "obl": obl, "city": city, "fobl": f_obl, "fcity": f_city,
              "tobl": t_obl, "tcity": t_city, "q": q, "air": air,
              # v166: демейки рол даректе көрүнбөсүн — шилтеме таза калсын
              "role": "" if role == "driver" else role,
              "lang": _lang()}
        st.update(over)
        if st.get("cat") != "air":      # v149: бөлүмдөн чыкканда
            st["air"] = ""
        parts = [f"{k}={quote(str(v))}" for k, v in st.items() if v]
        return "/?" + "&".join(parts)

    _NR = _now_routes(role)                               # v252
    html = render_template("index.html",
                           now_n=sum(_NR.values()),    # v249
                           routes=[dict(r, now=_NR.get((r.get("from_city"), r.get("to_city")), 0))
                                   for r in sel],      # v252
                           role=role,                  # v166
                           role_n=role_counts(),       # v166
                           cat=cat,
                           cat_counts=cat_counts,
                           oblasts=oblasts, districts=districts, city=city,
                           air=air, air_chips=air_chips,          # v149
                           obl=obl,
                           q=q,
                           suggest=suggest,
                           f_obl=f_obl, f_city=f_city,
                           t_obl=t_obl, t_city=t_city,
                           fo_opts=fo_opts, fc_opts=fc_opts,
                           to_opts=to_opts, tc_opts=tc_opts,
                           has_filter=has_filter,
                           all_cities=ALL_CITIES,
                           oblast_list=OBLAST_LIST,
                           filter_n=filter_n,
                           box_open=box_open,
                           show_filter=show_filter,
                           link=link,
                           total=sum(r["n"] for r in sel),
                           **_base_ctx())
    return _with_lang(make_response(html))


# ============ 🗺 v214: КАРТАДАН ============
# Ар бир активдүү жарыя «каяктан» шаарынын ордунда көрүнөт.
# Шаар PLACES'те жок болсо — облустун борборуна коюлат.
_OBL_CENTER = {
    "Бишкек": "бишкек", "Бишкек шаары": "бишкек", "Чүй облусу": "токмок",
    "Ош шаары": "ош", "Ош облусу": "ош", "Баткен облусу": "баткен",
    "Жалал-Абад облусу": "жалал-абад", "Нарын облусу": "нарын",
    "Талас облусу": "талас", "Ысык-Көл облусу": "каракол",
}


_COORD_FIX = {"Манас шаары": (40.933, 73.0)}     # v236: тизмеде жок болчу


def _map_coord(city):
    if city in _COORD_FIX:
        return _COORD_FIX[city]
    c = pickup.city_coord(city)
    if c:
        return c
    obl = CITY_OBLAST.get(city) or (city if city in _OBL_CENTER else "")
    k = _OBL_CENTER.get(obl or "")
    return pickup.city_coord(k) if k else None


# v236: ар бир облустун райондору жана шаарлары (картадагы баскычтар үчүн)
_OKEY = {"Чүй облусу": "Чүй", "Талас облусу": "Талас", "Ысык-Көл облусу": "Ысык-Көл",
         "Нарын облусу": "Нарын", "Жалал-Абад облусу": "Жалал-Абад", "Ош облусу": "Ош",
         "Ош шаары": "Ош", "Баткен облусу": "Баткен"}
_MAP_DIST = None


def _map_dist():
    """{облус: [[аты, ачкыч, lat, lon], ...]} — бир жолу эсептелет."""
    global _MAP_DIST
    if _MAP_DIST is not None:
        return _MAP_DIST
    out = {}
    try:
        from core.geo import DISTRICTS
        for o, cs in DISTRICTS.items():
            k = _OKEY.get(o)
            if not k:
                continue
            seen = {x[1] for x in out.get(k, [])}
            for c in cs:
                key = city_key(c)
                if not key or key in seen:
                    continue
                co = (_COORD_FIX.get(c) or pickup.city_coord(c)
                      or pickup.city_coord(re.sub(r" (шаары|району)$", "", c)))
                if not co:
                    continue
                seen.add(key)
                out.setdefault(k, []).append([c, key, co[0], co[1]])
    except Exception as e:
        print("[web] райондордун тизмеси:", e)
    _MAP_DIST = out
    return out


def _other_city(p):
    """Бишкек эмес жагы: Бишкекке баратса — каяктан, Бишкектен болсо — каякка."""
    frm, to = p.get("from_city") or "", p.get("to_city") or ""
    return to if frm == "Бишкек" else frm


# v235: облустардын чеги (Natural Earth, жөнөкөйлөтүлгөн)
try:
    _KG_OBL = open(os.path.join(os.path.dirname(__file__), "static", "kg_obl.json"), encoding="utf-8").read()
except Exception as _e:
    print("[web] kg_obl.json:", _e)
    _KG_OBL = "{}"


# v246: райондордун чеги (geoBoundaries) + кыргызча аттар.
# Ар бир районго биздин тизмедеги шаар/райондун координаты түшкөн
# полигон ошонун аты менен аталат.
_RAYON = None


def _pip(x, y, ring):
    ins = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]; xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            ins = not ins
        j = i
    return ins


def _ring_area_c(ring):
    a = cx = cy = 0.0
    for i in range(len(ring) - 1):
        x0, y0 = ring[i]; x1, y1 = ring[i + 1]
        k = x0 * y1 - x1 * y0
        a += k; cx += (x0 + x1) * k; cy += (y0 + y1) * k
    if abs(a) < 1e-12:
        xs = [p[0] for p in ring]; ys = [p[1] for p in ring]
        return 0.0, (sum(xs) / len(xs), sum(ys) / len(ys))
    return abs(a) / 2, (cx / (3 * a), cy / (3 * a))


def _map_rayon():
    global _RAYON
    if _RAYON is not None:
        return _RAYON
    out = []
    try:
        raw = json.load(open(os.path.join(os.path.dirname(__file__), "static", "kg_rayon.json"),
                             encoding="utf-8"))
        obl = json.loads(_KG_OBL or "{}")
        dist = _map_dist()
        for it in raw:
            big = max(it["r"], key=lambda r: _ring_area_c(r)[0])
            area, (clon, clat) = _ring_area_c(big)
            if not _pip(clon, clat, big):          # чийки форма — ичиндеги чекит
                clon, clat = big[len(big) // 2]
            hit = []
            for o, ds in dist.items():
                for d in ds:
                    if any(_pip(d[3], d[2], r) for r in it["r"]):
                        hit.append((o, d))
            if hit:
                # кичине полигон — шаар, чоң полигон — район
                pref = "шаары" if area < 0.03 else "району"
                hit.sort(key=lambda h: (not h[1][0].endswith(pref), h[1][0]))
                o, d = hit[0]
                name, key = d[0], d[1]
            else:
                o = next((n for n, rs in obl.items() if any(_pip(clon, clat, r) for r in rs)), "")
                name = re.sub(r"\s+(District|Rayon|Raion|City)$", "", it.get("n") or "", flags=re.I)
                key = ""
            out.append({"n": re.sub(r" (району|шаары)$", "", name), "full": name, "k": key, "o": o,
                        "c": [round(clat, 3), round(clon, 3)],
                        "r": [[[p[1], p[0]] for p in r] for r in it["r"]]})
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[web] райондор:", e)
    _RAYON = out
    return out


@app.route("/map/rayon")
def map_rayon():
    resp = jsonify(items=_map_rayon())
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/map")
def map_page():
    html = render_template("map.html", obl_json=_KG_OBL, map_dist=_map_dist(),    # v236
                           **_base_ctx())
    return _with_lang(make_response(html))


# v249: «Азыр жөнөйт» — онлайн, «Азыр» деп жазган же бүгүн бир сааттын ичинде чыгат
NOW_HOURS = 3      # v263


def _is_now(p, live=None):
    if live:
        return True
    lab = _date_label(p.get("date_text"), p.get("created_at"), "ky") or ""
    if not lab.startswith("Бүгүн"):
        return False
    tt = str(p.get("time_text") or "").strip().lower()
    if tt in ("азыр", "сейчас"):
        # v263: «Азыр» — жарыяланган убактан NOW_HOURS саатка гана
        try:
            return datetime.utcnow() - _as_dt(p.get("created_at")) <= timedelta(hours=NOW_HOURS)
        except Exception:
            return True
    mm = re.match(r"^(\d{1,2})[:.](\d{2})$", tt)
    if not mm:
        return False
    now = datetime.utcnow() + timedelta(hours=6)
    diff = int(mm.group(1)) * 60 + int(mm.group(2)) - (now.hour * 60 + now.minute)
    return -30 <= diff <= 60


def _now_routes(role):
    """v252: {(каяктан, каякка): азыр жөнөгөндөрдүн саны}"""
    out = {}
    try:
        live = _live_rows() if role == "driver" else {}
        for p in posts.search_posts(role)[:400]:
            if _is_now(p, live.get(p.get("id"))):
                k = (p.get("from_city"), p.get("to_city"))
                out[k] = out.get(k, 0) + 1
    except Exception as e:
        print("[web] азыр жөнөйт:", e)
    return out


def _now_count(role):
    return sum(_now_routes(role).values())


@app.route("/map/data")
def map_data():
    role = "passenger" if request.args.get("role") == "passenger" else "driver"
    items = []
    try:
        rows = posts.search_posts(role)[:400]
    except Exception as e:
        print("[web] карта маалыматы катасы:", e)
        rows = []
    live = _live_rows() if role == "driver" else {}     # v233
    for p in rows:
        lv = live.get(p.get("id"))
        a = ((round(lv["lat"], 3), round(lv["lon"], 3)) if lv
             else _map_coord(p.get("from_city")))
        if not a:
            continue
        b = _map_coord(p.get("to_city"))
        c = _card(p)
        items.append({
            "id": c["id"], "from": _v(p.get("from_city")), "to": _v(p.get("to_city")),
            "cat": _category_of(p), "lat": a[0], "lon": a[1],
            "air": _air_key(p),            # v217: manas_to, osh_from ...
            "tlat": b[0] if b else None, "tlon": b[1] if b else None,
            "name": c["name"], "car": c["car"], "seats": c["seats"],
            "people": c["people"], "bag": c["bag"], "price": c["price"],
            "date": c["date"], "time": c["time"], "ago": c["ago"],
            "vip": c["is_vip"], "has_phone": c["has_phone"],
            "live": bool(lv), "live_ago": lv["ago"] if lv else None,
            "live_min": lv["mins"] if lv else None,
            "hd": lv.get("hd") if lv else None,            # v234
            "obl": _oblast_of(p),                          # v235
            "dk": city_key(_other_city(p)),                # v236: районунун ачкычы
            "now": _is_now(p, lv),                         # v249
        })
    items.sort(key=lambda x: not x["live"])      # v233: онлайндар башында
    resp = jsonify(items=items, counts=role_counts())
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ============ 🟢 v233: АЙДООЧУ ОНЛАЙН ============
# Айдоочу /online бетинде «Онлайн болуу» басат — анын Бишкек
# жарыясы картада азыркы ордунда жашыл машина болуп көрүнөт.
# Телефон ар 15-60 секундда жайгашкан жерин жиберет; 10 мүнөт
# жаңыланбаса, картадан өзү өчөт (таблицадан өчүрүү да керек эмес).
LIVE_MIN = 60      # v265: экран өчсө да 1 саат картада
_live_ready = False


def _live_table(cur):
    global _live_ready
    if _live_ready:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS driver_live (
        post_id    INTEGER PRIMARY KEY,
        account_id INTEGER,
        lat        DOUBLE PRECISION,
        lon        DOUBLE PRECISION,
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    # v234: машина кай жакты карап турат (0 = түндүк, 90 = чыгыш)
    cur.execute("ALTER TABLE driver_live ADD COLUMN IF NOT EXISTS heading DOUBLE PRECISION")
    _live_ready = True


def _live_rows(account_id=None):
    """{post_id: {lat, lon, ago, mins}} — акыркы 10 мүнөттөгүлөр гана."""
    out = {}
    try:
        with db() as conn:
            cur = conn.cursor()
            _live_table(cur)
            conn.commit()
            q = ("SELECT post_id, lat, lon, heading, "
                 "EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - updated_at))::INT AS ago, "
                 "EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - started_at))::INT AS dur "
                 f"FROM driver_live WHERE updated_at > CURRENT_TIMESTAMP - INTERVAL '{LIVE_MIN} minutes'")
            args = ()
            if account_id:
                q += " AND account_id = %s"
                args = (account_id,)
            cur.execute(q, args)
            for r in cur.fetchall():
                out[r["post_id"]] = {"lat": r["lat"], "lon": r["lon"],
                                     "ago": max(0, int(r["ago"] or 0)),
                                     "mins": max(0, int(r["dur"] or 0)) // 60,
                                     "hd": r.get("heading")}      # v234
    except Exception as e:
        print("[web] онлайн айдоочулар:", e)
    return out


def _bishkek_route(p):
    frm, to = p.get("from_city") or "", p.get("to_city") or ""
    return "Бишкек" in (frm, to) and "аэропорт" not in (frm + " " + to).lower()


@app.route("/online")
def online_page():
    me = current_account()
    if not me:
        return redirect("/login?lang=" + _lang())
    try:
        mine = [p for p in posts.my_posts(me["account_id"], "driver") if _bishkek_route(p)]
    except Exception as e:
        print("[web] онлайн: жарыялар:", e)
        mine = []
    live = _live_rows(me["account_id"])
    live_pid = next((p["id"] for p in mine if p["id"] in live), None)
    html = render_template("online.html", mine=mine, live_pid=live_pid, **_base_ctx())
    resp = _with_lang(make_response(html))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/online/ping", methods=["POST"])
def online_ping():
    me = current_account()
    if not me:
        return jsonify(ok=False, error="login"), 401
    js = request.get_json(silent=True)
    if not isinstance(js, dict):
        return jsonify(ok=False, error="bad"), 400
    try:
        pid = int(js.get("post_id"))
        lat = float(js.get("lat"))
        lon = float(js.get("lon"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad"), 400
    if not (39.0 <= lat <= 43.6 and 69.0 <= lon <= 80.6):
        return jsonify(ok=False, error="out"), 400
    hd = None                                     # v234: багыт
    try:
        if js.get("heading") is not None:
            hd = float(js.get("heading")) % 360
    except (TypeError, ValueError):
        hd = None
    p = posts.get_post(pid)
    if (not p or not p.get("active") or p.get("role") != "driver"
            or p.get("account_id") != me["account_id"] or not _bishkek_route(p)):
        return jsonify(ok=False, error="none"), 404
    try:
        with db() as conn:
            cur = conn.cursor()
            _live_table(cur)
            # Бир айдоочу — бир эле онлайн жарыя
            cur.execute("DELETE FROM driver_live WHERE account_id = %s AND post_id <> %s",
                        (me["account_id"], pid))
            cur.execute("INSERT INTO driver_live (post_id, account_id, lat, lon, heading) "
                        "VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (post_id) DO UPDATE SET lat = EXCLUDED.lat, "
                        "lon = EXCLUDED.lon, updated_at = CURRENT_TIMESTAMP, "
                        "heading = COALESCE(EXCLUDED.heading, driver_live.heading), "
                        "started_at = CASE WHEN driver_live.updated_at < CURRENT_TIMESTAMP "
                        f"- INTERVAL '{LIVE_MIN} minutes' THEN CURRENT_TIMESTAMP "
                        "ELSE driver_live.started_at END",
                        (pid, me["account_id"], lat, lon, hd))
            conn.commit()
    except Exception as e:
        print("[web] онлайн ping:", e)
        return jsonify(ok=False, error="db"), 500
    return jsonify(ok=True)


@app.route("/online/count")
def online_count():
    """v238: менюдагы жашыл сан — азыр канча айдоочу онлайн, мен онлайнмынбы."""
    n, mine = 0, False
    me = current_account()
    try:
        with db() as conn:
            cur = conn.cursor()
            _live_table(cur)
            conn.commit()
            cur.execute("SELECT l.account_id FROM driver_live l JOIN posts p ON p.id = l.post_id "
                        "WHERE p.active = 1 AND l.updated_at > CURRENT_TIMESTAMP - INTERVAL "
                        f"'{LIVE_MIN} minutes'")
            rows = cur.fetchall()
        n = len(rows)
        if me:
            mine = any(r["account_id"] == me["account_id"] for r in rows)
    except Exception as e:
        print("[web] онлайн саны:", e)
    resp = jsonify(n=n, me=mine)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/online/off", methods=["POST"])
def online_off():
    me = current_account()
    if not me:
        return jsonify(ok=False, error="login"), 401
    try:
        with db() as conn:
            cur = conn.cursor()
            _live_table(cur)
            cur.execute("DELETE FROM driver_live WHERE account_id = %s", (me["account_id"],))
            conn.commit()
    except Exception as e:
        print("[web] онлайн off:", e)
        return jsonify(ok=False, error="db"), 500
    return jsonify(ok=True)


@app.route("/route")
def route():
    frm = (request.args.get("from") or "").strip()
    to = (request.args.get("to") or "").strip()
    # v166: ушул багытта айдоочуларды көрсөтөбүзбү же жүргүнчүлөрдү
    role = ("passenger" if request.args.get("role") == "passenger"
            else "driver")
    cards = []
    if frm and to:
        try:
            _rows = posts.search_posts(role, from_city=frm, to_city=to)
            _av = _ava_versions(r.get("account_id") for r in _rows)   # v290
            cards = []
            for _p in _rows:
                _c = _card(_p)
                _c["ava"] = _av.get(_p.get("account_id"), 0)
                cards.append(_c)
        except Exception as e:
            print("[web] издөө катасы:", e)
    html = render_template("route.html", frm=frm, to=to, cards=cards,
                           role=role,                  # v166
                           **_base_ctx())
    return _with_lang(make_response(html))


# ============ 📋 МЕНИН ЖАРЫЯЛАРЫМ (сайтта) ============
# Жарыяны ушул жерден түзөтөбүз: бош орун, убакыт, өчүрүү жана
# чогултуу картасы. Эрежелер боттогудай — ээси гана өзгөртө алат.

def _post_of_mine(post_id):
    """(аккаунт, жарыя) — кирбесе же бөтөн жарыя болсо None кайтат."""
    me = current_account()
    if not me:
        return None, None
    p = posts.get_post(post_id)
    if not p or p.get("account_id") != me["account_id"] or not p.get("active"):
        return me, None
    return me, p


def _set_post_fields(post_id, account_id, **fields):
    """Жарыянын талааларын жаңыртат (ээси гана)."""
    if not fields:
        return False
    sets = ", ".join(f"{k} = %s" for k in fields)
    vals = list(fields.values()) + [post_id, account_id]
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE posts SET {sets} WHERE id = %s AND account_id = %s", vals)
            conn.commit()
            return cur.rowcount > 0
    except Exception as e:
        print("[web] жарыяны жаңыртуу катасы:", e)
        return False


def _channel_refresh(post_id):
    """Каналдагы жарыяны жаңыртат. Ката болсо — унчукпай өтөбүз."""
    try:
        fn = getattr(_logic, "_refresh_channel", None)
        if fn:
            fn(post_id)
    except Exception as e:
        print("[web] каналды жаңыртуу катасы:", e)


def _channel_delete(p):
    try:
        if p.get("channel_msg_id"):
            from core import channel
            channel.delete(p["channel_msg_id"])
    except Exception as e:
        print("[web] каналдан өчүрүү катасы:", e)


@app.route("/myposts/seats/<int:post_id>", methods=["POST"])
def myposts_seats(post_id):
    me, p = _post_of_mine(post_id)
    if not me:
        return jsonify(error="auth"), 401
    if not p:
        return jsonify(error="none"), 404
    try:
        left = int((request.get_json(silent=True) or {}).get("seats"))
    except (TypeError, ValueError):
        return jsonify(error="bad"), 400
    if left < 0 or left > 8:
        return jsonify(error="bad"), 400

    if left == 0:
        # Унаа толду — жарыянын каналда туруусунун мааниси жок
        posts.deactivate_post(post_id, me["account_id"])
        _channel_delete(p)
        return jsonify(ok=True, closed=True)

    _set_post_fields(post_id, me["account_id"], seats=str(left))
    _channel_refresh(post_id)
    return jsonify(ok=True, seats=left)


# v262: убакыт өзгөрсө — «Азыр жөнөйм» (онлайн) өчөт
def _live_off_post(post_id):
    try:
        with db() as conn:
            cur = conn.cursor()
            _live_table(cur)
            cur.execute("DELETE FROM driver_live WHERE post_id = %s", (post_id,))
            n = cur.rowcount or 0
            conn.commit()
        return n > 0
    except Exception as e:
        print("[web] live off (убакыт):", e)
        return False


@app.route("/myposts/time/<int:post_id>", methods=["POST"])
def myposts_time(post_id):
    me, p = _post_of_mine(post_id)
    if not me:
        return jsonify(error="auth"), 401
    if not p:
        return jsonify(error="none"), 404
    val = ((request.get_json(silent=True) or {}).get("time") or "").strip()[:12]
    if val == "full":
        new_time = "Орун толгондо жолго чыгам"
    elif re.fullmatch(r"\d{1,2}:\d{2}", val):
        new_time = f"Саат {val}дө жолго чыгам"
    else:
        return jsonify(error="bad"), 400

    _set_post_fields(post_id, me["account_id"], time_text=new_time)
    _channel_refresh(post_id)
    off = _live_off_post(post_id)      # v262
    return jsonify(ok=True, time_text=new_time, live_off=off)


@app.route("/myposts/day/<int:post_id>", methods=["POST"])
def myposts_day(post_id):
    """v178: сапардын күнүн алмаштыруу — бүгүн же эртең.

    Айдоочунун сапары көп учурда бир күнгө жылат. Мурда ал үчүн
    жарыяны өчүрүп, баштан жазууга туура келчү. Саатты өзгөртүү
    кандай иштесе, бул да ошондой: ээси гана, ошол замат.
    """
    me, p = _post_of_mine(post_id)
    if not me:
        return jsonify(error="auth"), 401
    if not p:
        return jsonify(error="none"), 404

    val = str((request.get_json(silent=True) or {}).get("day") or "").strip()
    if val not in ("0", "1"):
        return jsonify(error="bad"), 400

    new_date = _logic.date_label(int(val))
    _set_post_fields(post_id, me["account_id"], date_text=new_date)
    _channel_refresh(post_id)
    off = _live_off_post(post_id) if val == "1" else False    # v262: эртеңге жылса
    return jsonify(ok=True, date_text=new_date, live_off=off)


@app.route("/myposts/delete/<int:post_id>", methods=["POST"])
def myposts_delete(post_id):
    me, p = _post_of_mine(post_id)
    if not me:
        return jsonify(error="auth"), 401
    if not p:
        return jsonify(error="none"), 404
    ok = posts.deactivate_post(post_id, me["account_id"])
    if ok:
        _channel_delete(p)
    return jsonify(ok=bool(ok))


@app.route("/myposts/pickup/<int:post_id>", methods=["POST"])
def myposts_pickup(post_id):
    """«🗺 Жүргүнчүлөрдү чогултуу» — айдоочунун картасын ачат."""
    me, p = _post_of_mine(post_id)
    if not me:
        return jsonify(error="auth"), 401
    if not p or p.get("role") != "driver":
        return jsonify(error="none"), 404
    try:
        _token, mtoken = pickup.create(post_id, me["account_id"])
    except Exception as e:
        print("[web] чогултуу катасы:", e)
        # v175: себеп экранда көрүнсүн — журналды аңдып издебей эле.
        # Бул дарек жарыянын ЭЭСИНЕ гана ачык, жогоруда текшерилген.
        return jsonify(error="fail", msg=str(e).strip()[:180]), 500
    return jsonify(ok=True, url="/pickup/m/" + mtoken)


@app.route("/myposts")
def myposts_page():
    """«📋 Менин жарыяларым» — кирген колдонуучунун жарыялары."""
    me = current_account()
    if not me:
        return redirect("/login?lang=" + _lang())
    try:
        rows = posts.my_posts(me["account_id"])
    except Exception as e:
        print("[web] жарыяларды алуу катасы:", e)
        rows = []
    # v172: ар бир жарыяда канча жүргүнчү белгиленген — бир сурам
    pk_counts = pickup.counts_for_posts([r.get("id") for r in rows])
    html = render_template("myposts.html", rows=rows,
                           pk_counts=pk_counts,
                           hours=_logic.day_hours(), **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/post")
def post_page():
    """«➕ Жарыя берүү» — сайттагы форма."""
    # v144: айдоочу жарыялоодон мурун окуй турган эскертүү.
    # Текст core/texts.py'де — ботто да, сайтта да бир эле.
    from core.texts import DRIVER_WARNING, DRIVER_WARNING_RU
    # v145: 6 коопсуздук эрежеси да ошол эле жерде ачылат
    from core.texts import DRIVER_SAFETY, DRIVER_SAFETY_RU
    _ru = (_lang() == "ru")
    warn = DRIVER_WARNING_RU if _ru else DRIVER_WARNING
    safety = DRIVER_SAFETY_RU if _ru else DRIVER_SAFETY
    # v149: ✈️ аэропорт багыттары жана тиешелүү аймактары
    from core.geo import AIRPORT_REGIONS
    airports = {
        "manas": {
            "name": "Манас аэропорту",
            "obl": AIRPORT_REGIONS.get("Манас аэропорту", []),
            "zone": ("Бишкек, Чуйская область" if _ru
                     else "Бишкек, Чүй облусу"),
        },
        "osh": {
            "name": "Ош аэропорту",
            "obl": AIRPORT_REGIONS.get("Ош аэропорту", []),
            "zone": ("город Ош, Ошская, Баткенская, Джалал-Абадская области"
                     if _ru else
                     "Ош шаары, Ош, Баткен, Жалал-Абад облустары"),
        },
    }
    html = render_template("post_form.html",
                           airports=airports,
                           driver_warning=warn,
                           driver_safety=safety,
                           all_cities=ALL_CITIES,
                           oblast_list=OBLAST_LIST,
                           hours=_logic.day_hours(),
                           today_label=_logic.date_label(0),
                           tomorrow_label=_logic.date_label(1),
                           **_base_ctx())
    return _with_lang(make_response(html))


def _time_gone(hhmm):
    """«Бүгүн» үчүн: убакыт өтүп кеткенби (30 мүнөт жеңилдик менен)."""
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", hhmm or "")
    if not m:
        return False
    now = datetime.utcnow() + timedelta(hours=6)     # Бишкек убактысы
    return int(m.group(1)) * 60 + int(m.group(2)) < now.hour * 60 + now.minute - 30


# ---- Сайттан жүктөлгөн сүрөт ----
WEB_PHOTO_MAX = 2_000_000      # 2 МБ (браузер өзү кичирейтип жиберет)


def _save_web_photo(data_url):
    """dataURL'ду базага сактап, токен кайтарат. Болбосо None."""
    import base64
    import secrets
    if not data_url or not data_url.startswith("data:image/"):
        return None
    head, _, b64 = data_url.partition(",")
    mime = head[5:].split(";")[0] or "image/jpeg"
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception as e:
        print("[web] сүрөттү окуу катасы:", e)
        return None
    if not raw or len(raw) > WEB_PHOTO_MAX:
        print("[web] сүрөт өтө чоң:", len(raw) if raw else 0)
        return None
    token = secrets.token_urlsafe(8)
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM web_photos WHERE created_at < "
                        "NOW() - INTERVAL '3 days'")
            cur.execute("INSERT INTO web_photos (token, mime, data) "
                        "VALUES (%s, %s, %s)", (token, mime, raw))
            conn.commit()
    except Exception as e:
        print("[web] сүрөттү сактоо катасы:", e)
        return None
    return token


@app.route("/wphoto/<token>")
def web_photo(token):
    """Сайттан жүктөлгөн сүрөт. Telegram да ушул жерден алат."""
    from flask import abort
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT mime, data FROM web_photos WHERE token = %s",
                        (token,))
            row = cur.fetchone()
    except Exception as e:
        print("[web] сүрөттү алуу катасы:", e)
        abort(404)
    if not row or row["data"] is None:
        abort(404)
    raw = row["data"]
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    resp = make_response(bytes(raw))
    resp.headers["Content-Type"] = row["mime"] or "image/jpeg"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/post/create", methods=["POST"])
def post_create():
    """Форманы кабыл алып, ырастоо шилтемелерин кайтарат.

    Жарыя бул жерде ЧЫКПАЙТ — адам ботто номерин ырастаганда гана
    чыгат. Ошондо лимит, төлөм жана каналга чыгаруу боттогудай болот.
    """
    from flask import jsonify
    d = request.get_json(silent=True) or {}
    role = "driver" if d.get("role") == "driver" else "passenger"
    frm = (d.get("from_city") or "").strip()[:60]
    to = (d.get("to_city") or "").strip()[:60]
    if not frm or not to or frm == to:
        return jsonify(ok=False, error=_t("Багытты туура тандаңыз.",
                                          "Выберите направление правильно."))
    # v230: бир гана «Бишкекке барам» / «Бишкектен кайтам»
    if "Бишкек" not in (frm, to) or "аэропорт" in (frm + to).lower():
        return jsonify(ok=False, error=_t(
            "Азыр бир гана Бишкекке же Бишкектен жарыя берүүгө болот.",
            "Сейчас можно дать объявление только в Бишкек или из Бишкека."))
    offset = 1 if str(d.get("date_offset")) == "1" else 0
    time_text = (d.get("time_text") or "").strip()[:20]
    if offset == 0 and _time_gone(time_text):
        return jsonify(ok=False,
                       error=_t("Бул убакыт өтүп кетти — «Эртең» тандаңыз.",
                                "Это время уже прошло — выберите «Завтра»."))
    data = {
        "name": (d.get("name") or "").strip()[:30],
        "from_city": frm, "to_city": to,
        "date_text": _logic.date_label(offset),
        "_date_offset": offset,
        "time_text": time_text,
        "price": (d.get("price") or "").strip()[:30],
        "comment": (d.get("comment") or "").strip()[:120],
    }
    if role == "driver":
        data["car"] = (d.get("car") or "").strip()[:40]
        data["seats"] = (d.get("seats") or "").strip()[:4]
    else:
        data["people_count"] = (d.get("people_count") or "").strip()[:4]
        # v166: формада 60 белги — сервер да ошончо кабыл алсын
        data["baggage"] = (d.get("baggage") or "").strip()[:60]

    # Сүрөт болсо — базага сактап, ачык шилтемесин жарыяга жазабыз
    ptoken = _save_web_photo(d.get("photo") or "")
    if ptoken:
        data["photo_url"] = (_https(request.url_root.rstrip("/"))
                             + "/wphoto/" + ptoken)

    token = webpost.create(role, data)

    # v137: сайтка кирген жана номери ырасталган адамды ботко
    # жибербейбиз — жарыя ошол замат чыгат.
    me = current_account()
    if me and me.get("verified_phone"):
        pid = None
        try:
            pid = _logic.web_publish_now(me, webpost.get(token))
        except Exception as e:
            print("[web] түз жарыялоо катасы:", e)
        if pid:
            p = posts.get_post(pid) or {}
            url = ("/route?from=" + quote(p.get("from_city") or "")
                   + "&to=" + quote(p.get("to_city") or ""))
            # v239: «Азыр жөнөйм» — жарыядан кийин түз онлайн болуу бетине
            if role == "driver" and d.get("go_live") and MAP_ON:    # v266
                return jsonify(ok=True, token=token, done=True, url=url,
                               live=f"/online?pid={pid}&go=1&lang={_lang()}")
            return jsonify(ok=True, token=token, done=True, url=url)
        # Чыкпай калса — төмөндөгү эски жол (бот аркылуу) иштейт

    wa_text = "ЫРАСТОО v_" + token
    return jsonify(ok=True, token=token,
                   tg=f"https://t.me/{BOT_USERNAME}?start=v_{token}",
                   wa=f"https://wa.me/{WA_BOT_NUMBER}?text={quote(wa_text)}")


@app.route("/post/status/<token>")
def post_status(token):
    from flask import jsonify
    row = webpost.get(token)
    if not row:
        return jsonify(status="expired")
    url = ""
    if row.get("status") == "done":
        p = posts.get_post(row.get("post_id")) or {}
        if p.get("from_city"):
            url = ("/route?from=" + quote(p["from_city"]) +
                   "&to=" + quote(p.get("to_city") or ""))
    resp = jsonify(status=row.get("status"), note=row.get("note") or "", url=url)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# Telegram шилтемеси ~1 саат жашайт, ошондуктан кештейбиз
_PHOTO_CACHE = {}      # post_id -> (url, качан алынды)
_PHOTO_TTL = 45 * 60   # 45 мүнөт


def _ava_versions(account_ids):
    """v290: {account_id: версия} — бир сурам менен, жарыя карточкалары үчүн."""
    ids = sorted({a for a in account_ids if a})
    if not ids:
        return {}
    try:
        with db() as conn:
            cur = conn.cursor()
            _ava_table(cur)
            conn.commit()
            cur.execute("SELECT account_id, EXTRACT(EPOCH FROM updated_at)::BIGINT AS v "
                        "FROM account_avatars WHERE account_id = ANY(%s)", (ids,))
            return {r["account_id"]: int(r["v"] or 0) for r in cur.fetchall()}
    except Exception as e:
        print("[web] аватарлар:", e)
        return {}


@app.route("/pava/<int:post_id>")
def post_author_ava(post_id):
    """v290: Жарыя ээсинин профиль сүрөтү (жарыя активдүү болсо гана)."""
    from flask import abort
    try:
        p = posts.get_post(post_id)
    except Exception as e:
        print("[web] жарыя аватары:", e)
        p = None
    if not p or not p.get("active") or not p.get("account_id"):
        abort(404)
    try:
        with db() as conn:
            cur = conn.cursor()
            _ava_table(cur)
            conn.commit()
            cur.execute("SELECT mime, data FROM account_avatars "
                        "WHERE account_id = %s", (p["account_id"],))
            row = cur.fetchone()
    except Exception as e:
        print("[web] жарыя аватары:", e)
        abort(404)
    if not row or row["data"] is None:
        abort(404)
    raw = row["data"]
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    resp = make_response(bytes(raw))
    resp.headers["Content-Type"] = row["mime"] or "image/jpeg"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/photo/<int:post_id>")
def post_photo(post_id):
    """Жарыянын сүрөтүн көрсөтөт.

    Эки булак болушу мүмкүн:
      photo_url — WhatsApp берген ачык шилтеме, түз багыттайбыз
      photo_id  — Telegram'дын file_id'си, браузер аны түшүнбөйт.
                  Ошондуктан getFile аркылуу түз шилтеме алабыз.

    Боттун токени эч качан браузерге чыкпайт: биз шилтемени өзүбүз
    алып, колдонуучуну ошого багыттайбыз.
    """
    import time
    from flask import redirect, abort

    p = posts.get_post(post_id)
    if not p or not p.get("active"):
        abort(404)

    if p.get("photo_url"):
        return redirect(p["photo_url"], code=302)

    fid = p.get("photo_id")
    if not fid:
        abort(404)

    hit = _PHOTO_CACHE.get(post_id)
    now = time.time()
    if hit and now - hit[1] < _PHOTO_TTL:
        return _proxy_photo(hit[0])

    from core import channel
    url = channel.file_url(fid)
    if not url:
        abort(404)
    _PHOTO_CACHE[post_id] = (url, now)
    return _proxy_photo(url)


def _proxy_photo(url):
    """Сүрөттү сервер өзү берет.

    Мурда браузер Telegram'га багытталчу, бирок ал шилтеменин ичинде
    боттун токени турат — ар ким көрө алмак. Эми байттарды өзүбүз
    өткөрөбүз, токен эч качан сыртка чыкпайт.
    """
    import requests
    from flask import Response, abort
    try:
        r = requests.get(url, timeout=20, stream=True)
        if r.status_code != 200:
            abort(404)
        return Response(
            r.iter_content(8192),
            mimetype=r.headers.get("Content-Type", "image/jpeg"),
            headers={"Cache-Control": "public, max-age=3600"})
    except Exception as e:
        print("[web] сүрөт берүү катасы:", e)
        abort(404)


@app.route("/push/key")
def push_key():
    """Браузерге ачык VAPID ачкычын берет.

    Ачкыч ачык болушу керек — браузер аны жазылуу үчүн колдонот.
    Жашыруун ачкыч бул жерде эч качан чыкпайт.
    """
    from flask import jsonify
    try:
        from core import push
        return jsonify({"key": push.VAPID_PUBLIC, "on": push.enabled()})
    except Exception:
        return jsonify({"key": "", "on": False})


@app.route("/push/routes", methods=["POST"])
def push_routes():
    """Ушул браузер кайсы багыттарга жазылган."""
    data = request.get_json(silent=True) or {}
    ep = (data.get("endpoint") or "").strip()
    if not ep:
        return jsonify({"routes": []})
    from core import push
    return jsonify({"routes": push.routes_of(ep)})


@app.route("/push/subscribe", methods=["POST"])
def push_subscribe():
    """Багытка жазылуу."""
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    # v159: браузер «subscription» деп жөнөтөт, бул жер «sub» деп
    # күтчү — ошондон жазылуу эч качан сакталбай калчу. Эми экөөн
    # тең кабыл алабыз (эски бет ачык турган браузерлер үчүн да).
    sub = data.get("subscription") or data.get("sub") or {}
    frm = (data.get("from") or "").strip()
    to = (data.get("to") or "").strip()
    if not (sub and frm and to):
        return jsonify({"ok": False}), 400
    # v230: бир гана Бишкек багыттарына жазылууга болот
    _bk = ("Бишкек", "Бишкек шаары")
    if (frm not in _bk and to not in _bk) or "аэропорт" in (frm + to).lower():
        return jsonify({"ok": False, "error": "bishkek_only"}), 400
    # v182: кимдин жарыясы күтүлөт. Эски беттер жибербейт —
    # анда мурдагыдай айдоочунун жарыясы.
    want = ("passenger" if data.get("want") == "passenger"
            else "driver")
    from core import push
    ok = push.subscribe(sub, frm, to, _lang(), want)
    return jsonify({"ok": bool(ok)})


@app.route("/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
    """Жазылуудан баш тартуу."""
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    ep = (data.get("endpoint") or "").strip()
    if not ep:
        return jsonify({"ok": False}), 400
    frm = (data.get("from") or "").strip() or None
    to = (data.get("to") or "").strip() or None
    from core import push
    # v182: рол берилсе — ошол рол гана өчөт
    w = (data.get("want") or "").strip()
    want = w if w in ("driver", "passenger") else None
    return jsonify({"ok": bool(push.unsubscribe(ep, frm, to, want))})


@app.route("/view/<int:post_id>", methods=["POST"])
def view_post(post_id):
    """Көрүү эсептегичи.

    Браузер ар бир жарыяны БИР ЖОЛУ гана билдирет — ал жагы
    route.html'деги кичине скриптте (localStorage) чечилет.
    Ошондуктан бетти жаңырткан сайын сан өспөйт.
    """
    posts.bump_views(post_id)
    return "", 204


# ── Номерди ачуу: скрейперлерден коргоо ─────────────────────────
# Номер барактын HTML'инде жок; баскыч басылганда ушул жерден алынат.
# Бир IP'ге саатына PHONE_LIMIT номер — адамга жетет, скрейперге жетпейт.
import threading as _threading
import time as _time

PHONE_LIMIT = 30
_PHONE_HITS = {}
_PHONE_LOCK = _threading.Lock()


def _client_ip():
    """Railway проксиси чыныгы IP'ни X-Real-IP же X-Forwarded-For'до берет."""
    ip = request.headers.get("X-Real-IP", "").strip()
    if not ip:
        xff = request.headers.get("X-Forwarded-For", "")
        ip = xff.split(",")[-1].strip() if xff else ""
    return ip or request.remote_addr or "?"


def _phone_allowed(ip):
    now = _time.time()
    with _PHONE_LOCK:
        hits = [t for t in _PHONE_HITS.get(ip, ()) if now - t < 3600]
        if len(hits) >= PHONE_LIMIT:
            _PHONE_HITS[ip] = hits
            return False
        hits.append(now)
        _PHONE_HITS[ip] = hits
        if len(_PHONE_HITS) > 5000:          # эстутум толбосун
            for k in [k for k, v in _PHONE_HITS.items()
                      if not v or now - v[-1] > 3600]:
                _PHONE_HITS.pop(k, None)
    return True


@app.route("/phone/<int:post_id>", methods=["POST"])
def reveal_phone(post_id):
    """Жарыянын номерин берет (Чалуу / Telegram / WhatsApp басылганда)."""
    from flask import jsonify
    ip = _client_ip()
    if not _phone_allowed(ip):
        print(f"[web] номер чеги: {ip}")
        return jsonify(error="limit"), 429
    p = posts.get_post(post_id)
    d = _digits(p.get("phone")) if p and p.get("active") else ""
    if not d:
        return jsonify(error="none"), 404
    resp = jsonify(phone=f"+{d}", tel=f"tel:+{d}",
                   tg=f"https://t.me/+{d}", wa=f"https://wa.me/{d}")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/wa")
def wa_redirect():
    """WhatsApp ботуна багыттоо — номер шилтемелерде көрүнбөйт.

    /wa?text=REF12 → https://wa.me/<WA_BOT_NUMBER>?text=REF12
    Номер алмашса, WA_BOT_NUMBER'ди гана өзгөртөсүз — эски
    шилтемелердин баары жаңы номерге барат.
    """
    from flask import redirect
    qs = request.query_string.decode("utf-8", "ignore")
    url = f"https://wa.me/{WA_BOT_NUMBER}" + (f"?{qs}" if qs else "")
    return redirect(url, code=302)


@app.route("/favorites")
def favorites_page():
    """«❤️ Тандалгандар» — телефондун өзүндө сакталат.

    Каттоо жок болгондуктан сервер эч нерсе билбейт: тизме
    браузердин эсинде (localStorage) турат жана ошол жерден
    чыгарылат.
    """
    html = render_template("favorites.html", **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/balance")
def balance_page():
    """«💼 Менин балансым» — ботко багыттайт.

    Сайт колдонуучуну тааныбайт (каттоо жок), ошондуктан балансты
    өзү көрсөтө албайт. Ботто болсо номер ырасталган — ал бардыгын
    билет.
    """
    me = current_account()
    if not me:
        return redirect("/login?lang=" + _lang())
    acc = _db.get_account(me["account_id"]) or me
    access_left = _left_text(acc.get("access_until"))
    vip_left = _left_text(acc.get("vip_until"))
    html = render_template(
        "balance.html",
        access_ok=bool(access_left), access_left=access_left or "",
        vip_ok=bool(vip_left), vip_left=vip_left or "",
        free_posts=acc.get("free_posts") or 0,
        phone=("+" + _digits(acc.get("verified_phone"))
               if acc.get("verified_phone") else ""),
        **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/invite")
def invite_page():
    """🎁 Досторду чакыруу — шилтеме, көчүрүү, бөлүшүү."""
    if not current_account():
        return redirect("/login?lang=" + _lang())
    html = render_template("invite.html", **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/pay")
def pay_page():
    """«💳 Төлөм төлөймүн» — эки ботко өтүү.

    Төлөм сайтта кабыл алынбайт: телефон ырастоо, чек текшерүү жана
    админ ырастоосу боттордо жүргүзүлөт. Ошондуктан бул бет жөн
    гана ботко багыттайт.
    """
    # v135: азырынча баары акысыз — төлөм бети жашырылган
    if FREE_MODE:
        return redirect("/invite?lang=" + _lang())
    from core.texts import (PAYMENT_AMOUNT, VIP_PRICE,
                            PASSENGER_POST_PRICE, PAYMENT_REQUISITES)
    html = render_template(
        "pay.html",
        pay_amount=PAYMENT_AMOUNT, vip_price=VIP_PRICE,
        post_price=PASSENGER_POST_PRICE,
        requisites=PAYMENT_REQUISITES,
        **_base_ctx())
    return _with_lang(make_response(html))


# ============ 💳 ТӨЛӨМ САЙТТА ============
# Колдонуучу эмне үчүн төлөөрүн тандап, чектин сүрөтүн ушул жерден
# жүктөйт. Чек админдин Telegram'ына боттогудай эле барат —
# admin.notify_payment() ошол эле функция, ырастоо жолу өзгөргөн жок.

RECEIPT_LIMIT = 6          # бир IP'ден саатына
_RECEIPT_HITS = {}


def _receipt_allowed(ip):
    now = _time.time()
    with _PHONE_LOCK:
        hits = [t for t in _RECEIPT_HITS.get(ip, ()) if now - t < 3600]
        if len(hits) >= RECEIPT_LIMIT:
            _RECEIPT_HITS[ip] = hits
            return False
        hits.append(now)
        _RECEIPT_HITS[ip] = hits
    return True


def _left_text(value):
    """access_until / vip_until → «3 күн 5 саат». Бүткөн болсо None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    secs = (dt - datetime.now()).total_seconds()
    if secs <= 0:
        return None
    days, rem = int(secs // 86400), int(secs % 86400)
    hours = rem // 3600
    ru = _lang() == "ru"
    if days:
        return (f"{days} дн. {hours} ч." if ru
                else f"{days} күн {hours} саат")
    if hours:
        return f"{hours} ч." if ru else f"{hours} саат"
    return f"{max(1, int(secs // 60))} мин." if ru else \
           f"{max(1, int(secs // 60))} мүнөт"


@app.route("/pay/receipt", methods=["POST"])
def pay_receipt():
    if FREE_MODE:                      # v135: төлөм жабык
        return jsonify(ok=False, error="off")
    """Сайттан жүктөлгөн чекти админге жиберет."""
    me = current_account()
    if not me:
        return jsonify(error="auth"), 401
    if not _receipt_allowed(_client_ip()):
        return jsonify(error="limit"), 429

    d = request.get_json(silent=True) or {}
    kind = (d.get("kind") or "").strip()
    if kind not in ("access", "vip", "post"):
        return jsonify(error="bad"), 400

    ptoken = _save_web_photo(d.get("photo") or "")
    if not ptoken:
        return jsonify(error="photo"), 400
    url = _https(request.url_root.rstrip("/")) + "/wphoto/" + ptoken

    try:
        from core import admin
        ok = admin.notify_payment(me, url, "сайт", kind)
    except Exception as e:
        print("[web] чекти жиберүү катасы:", e)
        ok = False
    return jsonify(ok=bool(ok))


@app.route("/bots")
def bots_page():
    """Эски «🤖 Боттор» бети — эми башкы бетке кайтарат.

    v165: ал бет Telegram менен WhatsApp'та жарыя берүү жөнүндө
    жазып турган, бул эми жалган — баары сайтта. Бетти өчүрдүк,
    бирок даректи калтырдык: кимдир бирөө эски шилтемени сактап
    койгон болсо, «бет табылган жок» дебей, сайттын өзүнө түшсүн.
    """
    return redirect("/?lang=" + _lang(), code=302)


@app.route("/alerts")
def alerts_page():
    """🔔 Кабарлар — багытка жазылуу бети.

    Жазылуунун өзү браузерде (push) иштейт, бул жерде тизме гана
    көрсөтүлөт: /push/key, /push/subscribe, /push/unsubscribe,
    /push/routes жолдору мурдагыдай колдонулат.
    """
    # v158: багыттар жана алардагы айдоочулардын саны.
    # Калыпка берилет да, багыт тандалганда браузер кошумча сурам
    # жибербей, ошол замат көрсөтөт.
    html = render_template("alerts.html",
                           all_cities=ALL_CITIES,
                           oblast_list=OBLAST_LIST,
                           routes=driver_routes(),
                           # v182: айдоочу тандаса — жүргүнчүлөрдүн саны
                           routes_p=driver_routes("passenger"),
                           **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/help")
def help_page():
    """«❓ Жардам» — боттогу нускаманын ошол эле тексти.

    Тексттер core/texts.py'ден алынат: бир жерде оңдосок, ботто да,
    сайтта да бирдей жаңырат.
    """
    lang = _lang()
    try:
        from core.texts import (GUIDE, FAQ_HOWTO, FAQ_POST, FAQ_FREE,
                                FAQ_SEARCH, FAQ_PAY, FAQ_CONTACT,
                                FAQ_SAFETY, FAQ_TROUBLE, FAQ_RULES,
                                FAQ_PRIVACY, DRIVER_SAFETY,
                                FAQ_PICKUP, FAQ_PICKUP_RU,
                                FAQ_AIR, FAQ_AIR_RU)   # v153
        from core.texts import HELP_NEWS, HELP_NEWS_RU          # v275
        blocks = [
            (_t("🆕 Жаңылыктар", "🆕 Что нового"),
             HELP_NEWS_RU if lang == "ru" else HELP_NEWS),
            (_t("📖 Нускама", "📖 Инструкция"), tr_render(GUIDE, lang)),
            (_t("➕ Жарыя кантип берем?", "➕ Как дать объявление?"),
             tr_render(FAQ_HOWTO, lang)),
            (_t("📝 Жарыя жөнүндө", "📝 Об объявлении"), tr_render(FAQ_POST, lang)),
            (_t("🎁 Акысызбы?", "🎁 Бесплатный доступ"), tr_render(FAQ_FREE, lang)),
            (_t("🔍 Издөө", "🔍 Поиск"), tr_render(FAQ_SEARCH, lang)),
            # v230: ✈️ Аэропорт бөлүмү алынды
            (_t("💳 Төлөм жана баалар", "💳 Оплата и цены"),
             tr_render(FAQ_PAY, lang)),
            # v280: «Жүргүнчүлөрдү чогултуу» бөлүмү алынды
            (_t("📞 Байланыш", "📞 Связь"), tr_render(FAQ_CONTACT, lang)),
            (_t("🛡 Коопсуздук", "🛡 Безопасность"), tr_render(FAQ_SAFETY, lang)),
            (_t("🚦 Айдоочунун коопсуздугу", "🚦 Безопасность водителя"),
             tr_render(DRIVER_SAFETY, lang)),
            (_t("🛠 Көйгөйлөр жана чечими", "🛠 Проблемы и решения"),
             tr_render(FAQ_TROUBLE, lang)),
            (_t("📜 Колдонуу эрежелери", "📜 Правила использования"),
             tr_render(FAQ_RULES, lang)),
            (_t("🔒 Купуялык", "🔒 Конфиденциальность"),
             tr_render(FAQ_PRIVACY, lang)),
        ]
    except Exception as e:
        print("[web] жардам текстин алуу катасы:", e)
        blocks = []
    html = render_template("help.html", blocks=blocks, **_base_ctx())
    return _with_lang(make_response(html))


# ============ 🔐 САЙТКА КИРҮҮ ============
# Браузер cookie аркылуу аккаунтка байланат. Ырастоо бот аркылуу
# болот: сайт код берет, бот аны таанып, аккаунтту байлайт.

SID_COOKIE = "tr_sid"


def current_account():
    """Кирген колдонуучу (же None).

    v157: эки оңдоо.
      • Бир сурам менен алынат (мурда экөө эле).
      • Бир беттин ичинде бир эле жолу базага барат: көп бетте бул
        функция эки жолу чакырылат — бети өзү жана жалпы маалымат
        үчүн. Экинчисинде эстелген жооп кайтарылат.
    """
    try:
        from flask import g
        if "_tr_me" in g:
            return g._tr_me
    except Exception:
        g = None

    me = None
    try:
        me = websession.account_of(request.cookies.get(SID_COOKIE))
        # v193: сайтка Кыргызстандын (+996) номери менен гана —
        # мурда кирип калган чет өлкө номери да кирбейт.
        _ph = "".join(ch for ch in str((me or {}).get("verified_phone") or "")
                      if ch.isdigit())
        if me and _ph and not (_ph.startswith("996") and len(_ph) == 12):
            me = None
    except Exception as e:
        print("[web] сессия катасы:", e)

    try:
        if g is not None:
            g._tr_me = me
    except Exception:
        pass
    return me


LOGIN_COOKIE = "tr_login"      # учурдагы кирүү коду (браузерде сакталат)


def _set_session_cookie(resp, account_id):
    sid = websession.open_session(account_id)
    resp.set_cookie(SID_COOKIE, sid,
                    max_age=websession.SESSION_DAYS * 86400,
                    httponly=True, samesite="Lax", secure=True, path="/")
    resp.delete_cookie(LOGIN_COOKIE, path="/")
    return resp


@app.route("/login")
def login_page():
    if current_account():
        return redirect("/me?lang=" + _lang())

    # Мурунку кодду кайра колдонобуз: Telegram'дан кайтканда бет
    # жаңырып, код өзгөрүп кетпеши керек.
    token = request.cookies.get(LOGIN_COOKIE) or ""
    row = websession.get(token) if token else None

    # Бот мурда эле ырастаган болсо — дароо киргизебиз
    # v193: код бир жолу гана колдонулат — колдонулган замат өчөт
    if row and row.get("account_id") and not row.get("expired"):
        _aid = websession.consume(token)
        if _aid:
            return _set_session_cookie(redirect("/me?lang=" + _lang()), _aid)
        row = None

    if not row or row.get("expired"):
        token = websession.start()

    wa_text = "КИРҮҮ l_" + token
    html = render_template(
        "login.html", token=token,
        tg_url=f"https://t.me/{BOT_USERNAME}?start=l_{token}",
        wa_url=f"https://wa.me/{WA_BOT_NUMBER}?text={quote(wa_text)}",
        **_base_ctx())
    resp = _with_lang(make_response(html))
    resp.set_cookie(LOGIN_COOKIE, token,
                    max_age=websession.TOKEN_MINUTES * 60,
                    samesite="Lax", secure=True, path="/")
    return resp


@app.route("/login/status/<token>")
def login_status(token):
    row = websession.get(token)
    if not row:
        return jsonify(status="expired")
    if row.get("expired"):
        return jsonify(status="expired")
    if not row.get("account_id"):
        resp = jsonify(status="pending")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # v193: код бир жолу гана — колдонулган замат базадан өчөт.
    # Бир убакта эки сурам келсе, cookie биринчисине гана берилет.
    _aid = websession.consume(token)
    resp = jsonify(status="done")
    resp.headers["Cache-Control"] = "no-store"
    if not _aid:
        return resp
    return _set_session_cookie(resp, _aid)


@app.route("/whoami")
def whoami():
    """Текшерүү: браузер кайсы cookie жөнөтүп жатат, кирдикпи?"""
    me = current_account()
    resp = jsonify(
        logged_in=bool(me),
        name=(me or {}).get("name") or (me or {}).get("first_name") or "",
        phone=(me or {}).get("verified_phone") or "",
        cookies=sorted(request.cookies.keys()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/logout")
def logout_page():
    sid = request.cookies.get(SID_COOKIE)
    websession.close_session(sid)
    resp = redirect("/me?lang=" + _lang())
    resp.delete_cookie(SID_COOKIE, path="/")
    # v193: эски кирүү коду браузерде калбасын
    resp.delete_cookie(LOGIN_COOKIE, path="/")
    return resp


def _name_from_posts(account_id):
    """v179: адамдын акыргы жарыясында жазган атын алып келет.

    Ат базада бар — жөн гана башка таблицада: адам ар бир
    жарыясында өз атын жазат. Аккаунтта ат жок болсо, ошондон
    алабыз.

    Ката болсо бош сап кайтарат: Кабинет аттын айынан
    ачылбай калбашы керек.
    """
    if not account_id:
        return ""
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM posts WHERE account_id = %s "
                        "AND COALESCE(TRIM(name), '') <> '' "
                        "ORDER BY id DESC LIMIT 1", (account_id,))
            row = cur.fetchone()
        return (row["name"] or "").strip() if row else ""
    except Exception as e:
        print("[web] атты издөө:", e)
        return ""


def _remember_name(account_id, name):
    """v179: табылган атты аккаунтка бир жолу жазып коёт.

    `first_name` бош болсо гана жазылат — адам кийин атын
    өзгөрткөн болсо, аны басып кетпейбиз.
    """
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE accounts SET first_name = %s "
                        "WHERE account_id = %s "
                        "AND COALESCE(TRIM(first_name), '') = ''",
                        (name, account_id))
            conn.commit()
    except Exception as e:
        print("[web] атты сактоо:", e)


@app.route("/me/name", methods=["POST"])
def me_name():
    """v193: ✏️ Кабинетте атты алмаштыруу."""
    me = current_account()
    if not me:
        return redirect("/login?lang=" + _lang())
    raw = request.form.get("name") or ""
    nm = " ".join(raw.replace("<", "").replace(">", "").split())
    if not (2 <= len(nm) <= 40):
        return redirect("/me?lang=%s&name=bad" % _lang())
    try:
        with db() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE accounts SET first_name = %s "
                        "WHERE account_id = %s", (nm, me.get("account_id")))
            conn.commit()
    except Exception as e:
        print("[web] атты алмаштыруу:", e)
        return redirect("/me?lang=%s&name=bad" % _lang())
    return redirect("/me?lang=%s&name=ok" % _lang())


# ============ v204: Кабинеттеги профиль сүрөтү ============
# Сүрөт браузерде эле 360x360'га кичирейтилип келет (~30 КБ).
# Базада сакталат: Railway'дин диски убактылуу.
AVATAR_MAX = 400_000            # 400 КБ'тан чоңун кабыл албайбыз
_ava_ready = False


def _ava_table(cur):
    """Таблица жок болсо — бир жолу түзөт."""
    global _ava_ready
    if _ava_ready:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS account_avatars (
        account_id INTEGER PRIMARY KEY,
        mime       TEXT,
        data       BYTEA,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    _ava_ready = True


def _img_mime(raw):
    """Файлдын ичинен анык түрүн аныктайт (аты/башы алдабасын)."""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _ava_version(account_id):
    """Сүрөт бар болсо — анын убактысы (кеш үчүн ?v=), жок болсо 0."""
    if not account_id:
        return 0
    try:
        with db() as conn:
            cur = conn.cursor()
            _ava_table(cur)
            conn.commit()
            cur.execute("SELECT EXTRACT(EPOCH FROM updated_at)::BIGINT AS v "
                        "FROM account_avatars WHERE account_id = %s",
                        (account_id,))
            row = cur.fetchone()
        return int(row["v"] or 0) if row else 0
    except Exception as e:
        print("[web] аватар версиясы:", e)
        return 0


# v289: менюдагы сүрөт үчүн кеш — ар бир бетте базага барбайбыз
_AVA_CACHE = {}


def _ava_version_cached(account_id):
    if not account_id:
        return 0
    now = _time.time()
    hit = _AVA_CACHE.get(account_id)
    if hit and now - hit[1] < 300:
        return hit[0]
    v = _ava_version(account_id)
    _AVA_CACHE[account_id] = (v, now)
    return v


@app.route("/me/photo", methods=["POST"])
def me_photo_save():
    """📷 Сүрөт коюу же өчүрүү. JSON гана кабыл алынат —
    башка сайттан жашыруун форма менен жиберүүгө болбойт."""
    import base64
    me = current_account()
    if not me:
        return jsonify(ok=False, error="login"), 401
    js = request.get_json(silent=True)
    if not isinstance(js, dict):
        return jsonify(ok=False, error="bad"), 400
    aid = me.get("account_id")
    _AVA_CACHE.pop(aid, None)            # v289
    try:
        if js.get("delete"):
            with db() as conn:
                cur = conn.cursor()
                _ava_table(cur)
                cur.execute("DELETE FROM account_avatars WHERE account_id = %s",
                            (aid,))
                conn.commit()
            return jsonify(ok=True)

        head, _, b64 = str(js.get("img") or "").partition(",")
        if not head.startswith("data:image/") or len(b64) > AVATAR_MAX * 4 // 3 + 8:
            return jsonify(ok=False, error="bad"), 400
        raw = base64.b64decode(b64, validate=False)
        mime = _img_mime(raw)
        if not mime or len(raw) > AVATAR_MAX:
            return jsonify(ok=False, error="bad"), 400
        with db() as conn:
            cur = conn.cursor()
            _ava_table(cur)
            cur.execute("INSERT INTO account_avatars (account_id, mime, data) "
                        "VALUES (%s, %s, %s) "
                        "ON CONFLICT (account_id) DO UPDATE SET "
                        "mime = EXCLUDED.mime, data = EXCLUDED.data, "
                        "updated_at = CURRENT_TIMESTAMP",
                        (aid, mime, raw))
            conn.commit()
    except Exception as e:
        print("[web] аватарды сактоо:", e)
        return jsonify(ok=False, error="db"), 500
    return jsonify(ok=True)


@app.route("/me/photo")
def me_photo():
    """Өз сүрөтүн гана берет. URL'де ?v= болгондуктан узак кештелет."""
    from flask import abort
    me = current_account()
    if not me:
        abort(404)
    try:
        with db() as conn:
            cur = conn.cursor()
            _ava_table(cur)
            conn.commit()
            cur.execute("SELECT mime, data FROM account_avatars "
                        "WHERE account_id = %s", (me.get("account_id"),))
            row = cur.fetchone()
    except Exception as e:
        print("[web] аватарды алуу:", e)
        abort(404)
    if not row or row["data"] is None:
        abort(404)
    raw = row["data"]
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    resp = make_response(bytes(raw))
    resp.headers["Content-Type"] = row["mime"] or "image/jpeg"
    resp.headers["Cache-Control"] = "private, max-age=31536000"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/me")

def me_page():
    """«👤 Кабинет» — тил, шилтемелер, платформа тууралуу."""
    # v172: «Менин жарыяларым» катарындагы сан — ичине кирбей
    # туруп эле жүргүнчү белгиленгенин көрсүн
    me = current_account()

    # v179: аккаунтта ат жок болсо — өз жарыясында жазган атын
    # алып, ошол замат аккаунтка көчүрөбүз. Мурда бул жерде
    # «Колдонуучу» деген жалпы сөз менен номер гана чыкчу.
    if me and not str(me.get("first_name") or "").strip():
        _nm = _name_from_posts(me.get("account_id"))
        if _nm:
            _remember_name(me.get("account_id"), _nm)
            me = dict(me)
            me["first_name"] = _nm

    pk_total = pickup.count_for_account(
        (me or {}).get("account_id")) if me else 0
    # Жаңы ат ушул замат көрүнсүн: `_base_ctx()` аккаунтты
    # өзүнчө окуйт, ошондуктан үстүнөн жазып коёбуз.
    ctx = _base_ctx()
    ctx["me"] = me
    # v204: профиль сүрөтү (жок болсо 0)
    ava_v = _ava_version((me or {}).get("account_id")) if me else 0
    html = render_template("me.html", pk_total=pk_total, ava_v=ava_v, **ctx)
    return _with_lang(make_response(html))


@app.errorhandler(500)
@app.errorhandler(Exception)
def _oops(e):
    """Ката чыкса — логго толук жазабыз, колдонуучуга жөнөкөй бет."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException) and e.code != 500:   # v290: 404 ж.б. өз кодун сактасын
        return e
    print("=" * 60)
    print("[web] КАТА:", request.path)
    traceback.print_exc()
    print("=" * 60)
    return ("<h2 style='font-family:sans-serif'>Кечиресиз, ката кетти</h2>"
            "<p style='font-family:sans-serif'>Бир аздан кийин кайра "
            "аракет кылыңыз.</p>"), 500


# ============ PWA (телефонго орнотуу) ============
# Эки файл тең web/static/ ичинде жатат, бирок сайттын ТҮБҮНӨН
# берилиши керек: service worker өз папкасынан жогорку беттерди
# башкара албайт. Ошондуктан өзүнчө жол жазабыз.

# ============ v257: Play Market ============
# Android тиркемеси (TWA) сайттын өзүн ачат. Google сайт менен
# тиркеме бир ээге таандык экенин ушул файл аркылуу текшерет.
# Railway өзгөрмөлөрү:
#   TWA_PACKAGE — тиркеменин пакет аты (мис. kg.taxitap.region)
#   TWA_SHA256  — кол коюу ачкычынын SHA-256 изи (бир нечесин
#                 үтүр менен жазса болот: өзүңүздүкү + Google Play'дики)

@app.route("/.well-known/assetlinks.json")
def assetlinks():
    pkg = (os.environ.get("TWA_PACKAGE") or "kg.taxitap.region").strip()
    fps = [x.strip().upper() for x in
           (os.environ.get("TWA_SHA256") or "").split(",") if x.strip()]
    # v258: GitHub курган ачкычтын изи — twa/sha256.txt
    try:
        _f = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "twa", "sha256.txt")
        with open(_f, encoding="utf-8") as _h:
            for _x in _h.read().replace(",", " ").split():
                _x = _x.strip().upper()
                if _x and _x not in fps:
                    fps.append(_x)
    except Exception:
        pass
    data = []
    if fps:
        data = [{
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {"namespace": "android_app",
                       "package_name": pkg,
                       "sha256_cert_fingerprints": fps},
        }]
    resp = make_response(json.dumps(data, ensure_ascii=False, indent=2))
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


@app.route("/privacy")
def privacy_page():
    """Купуялык саясаты — Play Market ушул шилтемени талап кылат."""
    lang = _lang()
    try:
        from core.texts import FAQ_PRIVACY
        body = tr_render(FAQ_PRIVACY, lang)
    except Exception as e:
        print("[web] купуялык тексти:", e)
        body = ""
    html = render_template("privacy.html", body=body, **_base_ctx())
    return _with_lang(make_response(html))



@app.route("/terms")
def terms_page():
    """v283: Колдонуучу келишими."""
    lang = _lang()
    try:
        from core.texts import FAQ_TERMS
        body = tr_render(FAQ_TERMS, lang)
    except Exception as e:
        print("[web] келишим тексти:", e)
        body = ""
    html = render_template("terms.html", body=body, **_base_ctx())
    return _with_lang(make_response(html))

_DEL_HITS = {}


@app.route("/delete-account", methods=["GET", "POST"])
def delete_account_page():
    """Аккаунтту өчүрүү өтүнмөсү. Өтүнмө админдин Telegram'ына барат."""
    me = current_account()
    st = request.args.get("st") or ""
    if request.method == "POST":
        if not me:
            return redirect("/login?lang=" + _lang())
        if request.form.get("sure") != "1":
            return redirect("/delete-account?lang=%s&st=sure" % _lang())
        aid = me.get("account_id")
        now = _time.time()
        if now - _DEL_HITS.get(aid, 0) > 3600:
            _DEL_HITS[aid] = now
            try:
                from core import admin as _adm
                chat = _adm._admin_chat_id()
                if chat:
                    _adm._tg_send(chat, (
                        "🗑 <b>Аккаунтту өчүрүү өтүнмөсү</b> (сайт)\n\n"
                        "ID: <code>%s</code>\nНомер: <code>%s</code>\n"
                        "Аты: %s\n\n7 күндүн ичинде өчүрүңүз." % (
                            aid, me.get("verified_phone") or "—",
                            (me.get("first_name") or "—")
                            .replace("<", "").replace(">", ""))))
            except Exception as e:
                print("[web] өчүрүү өтүнмөсү:", e)
        return redirect("/delete-account?lang=%s&st=ok" % _lang())
    html = render_template("delete_account.html", st=st,
                           support=_support_contact(), **_base_ctx())
    return _with_lang(make_response(html))


def _support_contact():
    try:
        from core.texts import SUPPORT_CONTACT
        return SUPPORT_CONTACT
    except Exception:
        return ""


@app.route("/manifest.json")
def manifest():
    """Тиркеменин аты, түсү, иконкалары."""
    return send_from_directory(app.static_folder, "manifest.json",
                               mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    """Кештөө жана «интернет жок» бети."""
    resp = make_response(send_from_directory(
        app.static_folder, "sw.js", mimetype="application/javascript"))
    # Түбүнөн берилгенин браузерге ырастайбыз
    resp.headers["Service-Worker-Allowed"] = "/"
    # Жаңы версия дароо жетсин
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ============ 🗺 ЖҮРГҮНЧҮЛӨРДҮ ЧОГУЛТУУ ============
# Айдоочу ботто баскыч басат → эки шилтеме алат:
#   /pickup/<token>     — жүргүнчүлөргө (бир баскыч: «мен ушул жердемин»)
#   /pickup/m/<mtoken>  — айдоочунун картасы, ирети жана навигатору
PICKUP_LIMIT = 15
_PICKUP_HITS = {}


def _pickup_allowed(ip):
    """Бир IP'ден саатына 15 чекит — бөтөн адам толтуруп салбасын."""
    now = _time.time()
    with _PHONE_LOCK:
        hits = [t for t in _PICKUP_HITS.get(ip, ()) if now - t < 3600]
        if len(hits) >= PICKUP_LIMIT:
            _PICKUP_HITS[ip] = hits
            return False
        hits.append(now)
        _PICKUP_HITS[ip] = hits
    return True


def _pickup_post(row):
    p = posts.get_post(row["post_id"]) if row else None
    return p or {}


def _https(url):
    """Браузер жайгашкан жерди https'те гана берет, ошондуктан
    шилтемени ар дайым https менен түзөбүз (локалдан башкасында)."""
    if url.startswith("http://") and "localhost" not in url and "127.0.0.1" not in url:
        return "https://" + url[len("http://"):]
    return url


def _pickup_far(trip, lat, lon):
    """v194: точка алыс болсо — ката сөздүгү, жакын болсо None.

    Текшерүү иштебей калса (ката) — точка кабыл алынат: жүргүнчү
    биздин катабыздан улам жолдо калбашы керек.
    """
    try:
        fc = (_pickup_post(trip) or {}).get("from_city") or ""
        ok, dist, lim = pickup.check_near(fc, lat, lon)
        if ok:
            return None
        return {"error": "far", "km": int(round(dist)), "limit": lim,
                "city": fc}
    except Exception as e:
        print("[web] чогултуу аралыгы:", e)
        return None


@app.route("/pickup/<token>")
def pickup_page(token):
    """Жүргүнчүнүн бети."""
    row = pickup.by_token(token)
    if not row:
        return make_response(_t("❌ Шилтеме эскирген же жараксыз.",
                                "❌ Ссылка устарела или неверна."), 404)
    html = render_template("pickup.html", token=token,
                           p=_pickup_post(row), **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/pickup/<token>/point", methods=["POST"])
def pickup_add_point(token):
    from flask import jsonify
    if not _pickup_allowed(_client_ip()):
        return jsonify(error="limit"), 429
    trip = pickup.by_token(token)
    if not trip:
        return jsonify(error="none"), 404
    d = request.get_json(silent=True) or {}
    try:
        lat, lon = float(d.get("lat")), float(d.get("lon"))
    except (TypeError, ValueError):
        return jsonify(error="bad"), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify(error="bad"), 400
    name = (d.get("name") or "").strip()[:40] or _t("Жүргүнчү", "Пассажир")
    # v194: точка жөнөй турган жердин жанында гана
    _far = _pickup_far(trip, lat, lon)
    if _far:
        return jsonify(**_far), 422
    pid = pickup.add_point(token, name, lat, lon)
    if not pid:
        return jsonify(error="full"), 409

    # v170: айдоочуга кабар. Кабар кошумча мүмкүнчүлүк — ката болсо
    # да чекит базада калды, жүргүнчүгө эч нерсе билинбешин керек.
    try:
        push.notify_pickup(trip.get("mtoken"), name,
                           len(pickup.points(token)))
    except Exception as e:
        print("[web] чогултуу кабары жөнөтүлгөн жок:", e)

    # v171: номери браузерде эстелет — кийин ордун тактаганда
    # экинчи чекит кошулбасын
    return jsonify(ok=True, id=pid)


@app.route("/pickup/<token>/point/<int:pid>", methods=["POST"])
def pickup_move_point(token, pid):
    """v171: мурда коюлган чекиттин ордун тактоо.

    Айдоочуга кабар жиберилбейт: орун жылдырылганда ал мурунтан
    эле билет, ар бир жылдырууда кабар келсе тажатып жиберет.
    """
    from flask import jsonify
    if not _pickup_allowed(_client_ip()):
        return jsonify(error="limit"), 429
    _trip = pickup.by_token(token)
    if not _trip:
        return jsonify(error="none"), 404
    d = request.get_json(silent=True) or {}
    try:
        lat, lon = float(d.get("lat")), float(d.get("lon"))
    except (TypeError, ValueError):
        return jsonify(error="bad"), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify(error="bad"), 400
    name = (d.get("name") or "").strip()[:40] or _t("Жүргүнчү", "Пассажир")
    # v194: жылдырганда да жөнөй турган жердин жанында гана
    _far = _pickup_far(_trip, lat, lon)
    if _far:
        return jsonify(**_far), 422
    # Чекит табылбады — айдоочу аны өчүрүп салган. Браузер муну
    # көрүп, жаңы чекит кошот.
    if not pickup.move_point(token, pid, name, lat, lon):
        return jsonify(ok=False, error="gone"), 404
    return jsonify(ok=True, id=pid)


@app.route("/pickup/m/<mtoken>")
def pickup_map_page(mtoken):
    """Айдоочунун бети — карта, ирет, навигатор."""
    row = pickup.by_token(mtoken, manager=True)
    if not row:
        return make_response(_t("❌ Шилтеме эскирген же жараксыз.",
                                "❌ Ссылка устарела или неверна."), 404)
    p = _pickup_post(row)
    center = pickup.city_coord(p.get("from_city")) or (42.8746, 74.5698)
    share = _https(request.url_root.rstrip("/")) + "/pickup/" + row["token"]
    html = render_template("pickup_map.html", mtoken=mtoken, p=p,
                           center=center, share_url=share, **_base_ctx())
    return _with_lang(make_response(html))


@app.route("/pickup/m/<mtoken>/data")
def pickup_map_data(mtoken):
    from flask import jsonify
    row = pickup.by_token(mtoken, manager=True)
    if not row:
        return jsonify(error="none"), 404
    p = _pickup_post(row)
    pts = pickup.order_points(pickup.points(row["token"]),
                              pickup.city_coord(p.get("to_city")))
    # v194: ар бир жүргүнчү жөнөй турган жерден канча алыс
    _fc = pickup.city_coord(p.get("from_city"))
    _lim = pickup.near_limit(p.get("from_city"))
    for _pt in pts:
        try:
            if _fc:
                _pt["dist"] = round(pickup.km(_fc, (_pt["lat"], _pt["lon"])), 1)
                _pt["far"] = bool(_lim and _pt["dist"] > _lim)
        except Exception:
            pass
    resp = jsonify(points=pts,
                   nav=pickup.nav_links(pts, pickup.city_coord(p.get("to_city"))))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/pickup/m/<mtoken>/del/<int:point_id>", methods=["POST"])
def pickup_map_del(mtoken, point_id):
    from flask import jsonify
    row = pickup.by_token(mtoken, manager=True)
    if not row:
        return jsonify(error="none"), 404
    pickup.del_point(row["token"], point_id)
    return jsonify(ok=True)


@app.route("/pickup/m/<mtoken>/notify", methods=["POST"])
def pickup_notify_on(mtoken):
    """v170: айдоочу ушул чогултуунун кабарына жазылат."""
    from flask import jsonify
    if not pickup.by_token(mtoken, manager=True):
        return jsonify(ok=False, error="none"), 404
    d = request.get_json(silent=True) or {}
    # Браузер «subscription» деп жөнөтөт; эски бет «sub» дешиси мүмкүн
    sub = d.get("subscription") or d.get("sub") or {}
    ok = False
    try:
        ok = push.subscribe_pickup(sub, mtoken, _lang())
    except Exception as e:
        print("[web] чогултууга жазылуу катасы:", e)
    return jsonify(ok=bool(ok))


@app.route("/pickup/m/<mtoken>/notify/off", methods=["POST"])
def pickup_notify_off(mtoken):
    """v170: ушул чогултуунун кабарын өчүрөт."""
    from flask import jsonify
    d = request.get_json(silent=True) or {}
    try:
        push.unsubscribe_pickup((d.get("endpoint") or "").strip(), mtoken)
    except Exception as e:
        print("[web] чогултуу кабарын өчүрүү катасы:", e)
    return jsonify(ok=True)


@app.route("/healthz")
def healthz():
    return "ok", 200


def run(host="0.0.0.0", port=None):
    port = port or int(os.environ.get("PORT", 8080))
    print(f"🌐 Сайт башталды. http://{host}:{port}")
    # Продакшен сервер. waitress жок болсо (мис. Termux) — эски жол
    try:
        from waitress import serve
    except ImportError:
        serve = None
    if serve:
        print("[web] waitress сервери башталды")
        serve(app, host=host, port=port, threads=8)
    else:
        app.run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    run()
