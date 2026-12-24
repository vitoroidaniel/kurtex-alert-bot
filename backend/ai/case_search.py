"""What a person asks the assistant for, and which recorded cases really match it.

understand() turns a message in English, Romanian, Russian or Spanish into a small plan: units, problems, status,
dates, how many. find() applies that plan to the cases. Nothing here guesses: a unit comes only from the person's
own words, never from an earlier answer, and a case matches only when it names the same problem.
"""
import re
import unicodedata
from datetime import date, timedelta
from difflib import get_close_matches


def fold(value):
    """Lowercase, one kind of space and apostrophe, no Latin accents. Cyrillic letters stay as they are."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    text = "".join(ch if "а" <= ch <= "я" else unicodedata.normalize("NFD", ch)[0] for ch in text if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[`’‘´]", "'", text)).strip()


_BAD = r"(?:leak\w*|rip\w*|broke\w*|blown|blew|damaged?|torn|cut|bust\w*|burst|crack\w*|bad|disconnect\w*|hole|pop\w*)"
_AIR_PART = r"(?:air ?(?:lines?|hoses?|bags?|fittings?|tanks?|chambers?|valves?|dryer)|glad ?hands?|brake chambers?)"
# key: (names shown in en, ro, ru, es; words that mean this problem in a question or a case)
TOPICS = {
    "air_leak": (("air leak", "pierdere de aer", "утечка воздуха", "fuga de aire"),
        rf"air ?leaks?|air (?:is )?leaking|leak\w* (?:of )?air|(?:los\w+|low|no|build\w*) air(?: pressure)?\b|air (?:pressure )?(?:low|loss)|{_BAD}[^.;,]{{0,24}}\b{_AIR_PART}|{_AIR_PART}[^.;,]{{0,24}}\b{_BAD}"
        r"|(?:pierd\w*|scap\w*|scurg\w*) (?:de )?aer(?:ul)?|утечк\w* воздух\w*|(?:травит|спускает|теряет|уходит) воздух|воздух (?:травит|уходит)|(?:fuga|perdida|escape|pierde)s? (?:de )?aire"),
    "air_bag": (("air bag / suspension", "pernă de aer / suspensie", "пневмоподушка / подвеска", "bolsa de aire / suspensión"),
        r"air ?bags?|suspension|leaf springs?|shock absorbers?|shocks?\b|pern\w* de aer|suspensi\w*|arcuri?|amortizoa?r\w*|пневмоподуш\w*|подвеск\w*|рессор\w*|bolsas? de aire"),
    "tire": (("tire", "anvelopă", "шина", "llanta"),
        r"\bt[iy]res?\b|\bblow ?outs?\b|retread|anvelop\w*|cauciuc\w*|\bpan[ae] (?:de|la) (?:roata|cauciuc)|шин[аыеуо]?\w{0,2}\b|покрышк\w*|llantas?|neumatic[oa]s?"),
    "wheel": (("wheel / hub", "roată / butuc", "колесо / ступица", "rueda / cubo"),
        r"wheel (?!chock)\w*|\bwheels?\b|\brims?\b|\bhubs?\b|hub ?caps?|\bstuds?\b|lug nuts?|roat[ai]\b|roti(?:le)?\b|jant\w*|butuc\w*|prezoan\w*|колес\w*|ступиц\w*|шпильк\w*|\brueda\w*|\brines?\b"),
    "brake": (("brakes", "frâne", "тормоза", "frenos"),
        r"\bbrakes?\b|breakes|brake ?(?:pads?|shoes?|drums?|rotors?)|slack adjuster|\bfran[aei]\w*|тормоз\w*|\bfrenos?\b"),
    "abs": (("ABS", "ABS", "ABS", "ABS"), r"\babs\b"),
    "no_start": (("won't start / dead battery", "nu pornește / baterie", "не заводится / аккумулятор", "no arranca / batería"),
        r"(?:won'?t|wont|doesn'?t|does not|not|can'?t|failed to|didn'?t) (?:start|crank|turn on)\w*|no[ -](?:start|crank)|dead (?:truck|battery|batteries)|(?:truck|unit|engine) (?:is )?dead|batter(?:y|ies)|jump ?start|starter\b"
        r"|nu (?:mai )?porn\w*|baterie\w*|baterii|acumulator\w*|demaror\w*|не завод\w*|аккумулятор\w*|стартер\w*|no (?:arranca|enciende|prende)|bateri\w*"),
    "charging": (("alternator / charging", "alternator / încărcare", "генератор / зарядка", "alternador / carga"),
        r"alternator\w*|not charging|charging (?:system|alarm|issue)|low voltage|генератор\w*|alternador\w*"),
    "check_engine": (("check engine light", "martor motor", "check engine", "check engine"),
        r"check engine|engine light|\bcel\b|martor\w* (?:de )?(?:la )?motor|engine (?:derat\w*|shut\w*|warning)|\bderat\w*|чек (?:энджин|двигател\w*)|luz (?:del|de) motor"),
    "aftertreatment": (("DEF / DPF", "DEF / DPF", "DEF / DPF", "DEF / DPF"),
        r"\bdef\b|\bdpf\b|\bscr\b|\bnox\b|regen\w*|adblue|aftertreatment|urea|мочевин\w*|сажев\w*"),
    "coolant": (("coolant / overheating", "antigel / supraîncălzire", "антифриз / перегрев", "refrigerante / sobrecalentamiento"),
        r"coolant\w*|antifreeze|radiators?\b|overheat\w*|over heat\w*|water pump|thermostat|high (?:engine )?temp\w*|antigel\w*|supraincal\w*|radiatoru?l?\b|антифриз\w*|перегрев\w*|радиатор\w*|anticongelante|sobrecalent\w*|radiador\w*"),
    "oil": (("oil", "ulei", "масло", "aceite"),
        r"\boil\b|\bulei\w*|масл[оау]\w{0,2}\b|\baceite\b"),
    "fuel": (("fuel", "combustibil", "топливо", "combustible"),
        r"\bfuel\b|\bdiesel\b|injectors?\b|combustibil\w*|motorin\w*|injectoa?r\w*|топлив\w*|форсун\w*|соляр\w*|combustible"),
    "turbo": (("turbo", "turbină", "турбина", "turbo"), r"\bturbo\w*|low boost|\bturbin\w*|турб\w*"),
    "transmission": (("transmission / clutch", "transmisie / ambreiaj", "трансмиссия / сцепление", "transmisión / embrague"),
        r"transmission\w*|gear ?box|clutch\w*|(?:won'?t|can'?t|not) (?:shift|go in(?:to)? gear)\w*|drive ?(?:shaft|line)|differential|transmisi\w*|ambreiaj\w*|cutie de viteze|cutia de viteze|коробк\w* передач|трансмисси\w*|сцеплени\w*|embrague"),
    "steering": (("steering", "direcție", "рулевое управление", "dirección"), r"steering\w*|tie rods?|alignment|directi[ae]\b|volan\w*|рулев\w*|руль|direccion"),
    "tandem": (("sliding tandems", "tandem", "тандем", "tándem"), r"tandems?\b|tandemu\w*|тандем\w*"),
    "lights": (("lights", "lumini", "свет / фары", "luces"),
        r"\blights?\b(?! ?(?:snow|rain))|\blamps?\b|head ?lights?|tail ?lights?|\blumini(?:le)?\b|\bfaru\w*|\bbec\w{0,3}\b|\bфар[аыу]?\b|фонар\w*|\bluces\b|\bluz\b"),
    "wiring": (("wiring / electrical", "instalație electrică", "электрика", "cableado"),
        r"wir(?:e|es|ing)\b|harness|\bfuses?\b|electrical|pigtail|\bcablu\w*|cablaj\w*|electric[ae]?\b|sigurant\w*|проводк\w*|предохранител\w*|электрик\w*|cableado|fusible\w*"),
    "reefer_unit": (("reefer unit / alarm", "agregat frigorific / alarmă", "рефрижератор / ошибка", "equipo de refrigeración"),
        r"reefer (?:unit|alarm|issue|problem|not|won'?t|fail\w*|code|shut\w*|down)|thermo ?king|carrier unit|alarm (?:code )?\d+|set ?point|not (?:cooling|holding temp\w*)|refrigerant|freon|unit shut ?down|agregat\w*|nu (?:mai )?raceste|не (?:холодит|морозит|держит температур\w*)|no enfria"),
    "door": (("doors", "uși", "двери", "puertas"), r"\bdoors?\b|hinges?\b|\busa\b|\busi(?:le)?\b|usii\b|двер\w*|puertas?\b"),
    "glass": (("windshield / glass / mirror", "parbriz / geam / oglindă", "лобовое стекло / зеркало", "parabrisas / vidrio / espejo"),
        r"wind ?(?:shield|screen)s?(?! wip)|\bglass\b|mirrors?\b|parbriz\w*|\bgeam\w*|oglin[dz]\w*|лобов\w*|стекл\w*|зеркал\w*|parabrisas|vidrio\w*|espejo\w*"),
    "wipers": (("wipers", "ștergătoare", "дворники", "limpiaparabrisas"), r"wipers?\b|stergatoa?r\w*|дворник\w*|limpiaparabrisas"),
    "mudflap": (("mud flap / fender", "apărătoare de noroi", "брызговик", "guardafango"), r"mud ?flaps?|\bfenders?\b|aparatoa?r\w*|брызговик\w*|guardafango\w*|loder\w*"),
    "bumper": (("bumper / body damage", "bară / caroserie", "бампер / кузов", "defensa / carrocería"), r"bumpers?\b|\bhood\b|deer ?guard|accident\w*|body damage|\bcapot\w*|caroserie|бампер\w*|капот\w*|авари\w*|дтп|parachoques|choque"),
    "landing_gear": (("landing gear / fifth wheel", "picioare remorcă / șa", "опоры / седло", "patas / quinta rueda"),
        r"landing gears?|(?:5th|fifth) wheel|king ?pin|picioare\w*|\bsaua\b|седл\w*|quinta rueda"),
    "belt": (("belt", "curea", "ремень", "correa"), r"\bbelts?\b|\bcurea\w*|\bcurele\w*|\bремен\w*|\bремн\w*|\bcorreas?\b"),
    "heat_ac": (("cabin heat / AC", "căldură / aer condiționat", "печка / кондиционер", "calefacción / aire acondicionado"),
        r"(?:no|not) heat\w*|heaters?\b|\ba/?c\b(?! ?\d)|air condition\w*|\bapu\b|aer conditionat|incalzire\w*|кондиционер\w*|печк\w*|aire acondicionado|calefaccion"),
    "service": (("PM / inspection", "revizie / inspecție", "ТО / инспекция", "mantenimiento / inspección"),
        r"\bpm\b|oil change|\bdot\b|inspection\w*|schimb\w* (?:de )?ulei|revizi\w*|inspecti[ae]\w*|техосмотр\w*|замен\w* масла|inspeccion\w*|cambio de aceite"),
    "stuck": (("stuck / towing", "blocat / tractare", "застрял / буксировка", "atascado / grúa"), r"\bstuck\b|\btow\w*\b|winch\w*|\bditch\b|impotmolit\w*|tracta(?:re|t)\w*|застрял\w*|буксир\w*|эвакуатор\w*|\bgrua\b|atascad\w*"),
}
_TOPIC_RES = {key: re.compile(rx) for key, (_, rx) in TOPICS.items()}
LANGS = ("en", "ro", "ru", "es")

_CASE = r"(?:cases?|records?|tickets?|breakdowns?|reports?|caz(?:ul|uri|urile|urilor)?|case?uri(?:le)?|cheisuri\w*|кейс\w*|заявк\w*|случа\w*|casos?|averias?)"
_RECENT = r"(?:most recent|recent(?:ly|e|a|i|es)?|latest|newest|last|past|current|ultim(?:ul|a|ele|ii|o|os|as|ile)|recientes?|последн\w*|недавн\w*|свеж\w*)"
_UNIT_WORD = r"(?:units?|trucks?|trailers?|reefers?|unitat(?:ea|ii|e)|camion(?:ul|ului)?|remorc(?:a|ii)|tir(?:ul)?|юнит\w*|трак\w*|грузовик\w*|прицеп\w*|unidad|remolque)"
_UNIT_RE = re.compile(rf"\b{_UNIT_WORD}\s*(?:number|no\.?|nr\.?|№)?\s*[#:]?\s*(?=[a-z-]*\d)([a-z0-9][a-z0-9-]{{1,9}})\b")
_NOT_UNIT_RE = re.compile(r"\b(?:not (?:related to|for|about|on|from)|other than|besides|except(?: for)?|excluding|without|not|fara|in afara de|cu exceptia|exceptand|nu (?:pentru|de la|despre)|кроме|без|не (?:по|про|для)|excepto|sin|menos)\s+"
                          rf"(?:(?:the|la|el|cel[ea]?)\s+)?(?:{_UNIT_WORD}\s*#?\s*)?(?=[a-z-]*\d)([a-z0-9][a-z0-9-]{{1,9}})\b")
_CODE_RE = re.compile(r"\b(?:spn|fmi|dtc|mid|sid|pid|code|cod(?:ul)?|alarm\w*|код\w*|codigo)\s*#?:?\s*\d+(?:\s*[/-]\s*\d+)?|\$\s?\d[\d,.]*|\b\d+\s?(?:psi|bar|kpa|mph|km|miles?|mi|volts?|v|f|c|lbs?|gal|am|pm)\b|\b\d{1,2}:\d{2}\b")
_DAYS = {"day": 1, "zi": 1, "дн": 1, "ден": 1, "dia": 1, "week": 7, "sapt": 7, "нед": 7, "sem": 7, "month": 30, "lun": 30, "мес": 30, "mes": 30}
_SPAN_RE = re.compile(rf"\b(?:{_RECENT}|in|within|за|din|en|los|las)?\s*(?:(\d{{1,3}})\s*(?:de )?)(day|zi|дн|ден|dia|week|sapt|нед|sem|month|lun|мес|mes)\w*\b(?: in urma| ago)?")
_PERIODS = (("today", r"\btoday\b|\bazi\b|\bastazi\b|\bсегодня\b|\bhoy\b"),
            ("yesterday", r"\byesterday\b|\bieri\b|\bвчера\b|\bayer\b"),
            ("week", r"\bthis week\b|saptaman\w* (?:asta|aceasta)|на этой неделе|esta semana|(?:last|past) week\b|saptaman\w* trecuta|прошл\w* недел\w*|semana pasada"),
            ("month", r"\bthis month\b|lun\w* (?:asta|aceasta)|в этом месяце|этот месяц|este mes"),
            ("last_month", r"\b(?:last|past) month\b|luna trecuta|прошл\w* месяц\w*|mes pasado"))
_OPEN_RE = re.compile(r"\b(?:still open|open(?:ed)?|active|unresolved|not (?:done|closed|fixed)|pending|deschis\w*|activ[eai]?\b|nerezolvat\w*|neinchis\w*|открыт\w*|активн\w*|не ?решен\w*|abiert[oa]s?|activ[oa]s|sin resolver)\b")
_DONE_RE = re.compile(r"\b(?:closed|done|resolved|completed|inchis\w*|rezolvat\w*|terminat\w*|закрыт\w*|решен\w*|cerrad[oa]s?|resuelt[oa]s?)\b")
_VEHICLES = (("truck", r"\btrucks?\b|\btractors?\b|\bcamioa?n\w*|\btir(?:uri|ul)?\b|грузовик\w*|\bтрак\w*|\bcamiones?\b"),
             ("trailer", r"\btrailers?\b|\bremorc\w*|\btraile?r\w*|прицеп\w*|\bremolques?\b"),
             ("reefer", r"\breefers?\b|\breefer\w*|\bfrigider\w*|\bfrigorific\w*|рефрижератор\w*|\bрефк?\w*"))
_MANY_RE = re.compile(r"\bhow many\b|\bnumber of\b|\bcount\b|\bcat[ei]\b|\bcat de mult\w*|\bnumarul\b|\bсколько\b|\bcuant[oa]s\b")
_SHOW_RE = re.compile(r"\b(?:show|find|list|give|search|look up|pull|get|arata\w*|gase\w*|cauta\w*|listeaza|da-?mi|vreau|afiseaza|покажи\w*|найди\w*|дай\w*|список|muestra\w*|busca\w*|dame|lista)\b")
_ADVICE_RE = re.compile(
    r"\b(?:how (?:to|do|can|should|would|did)|what (?:causes?|to|should|could|can|does|is|are|if|was|happened)|why|should (?:i|we|he|the)|could it|can (?:i|he|we)|explain\w*|analy[sz]\w*|summari[sz]\w*|recommend\w*|suggest\w*|advi[sc]e|diagnos\w*|troubleshoot\w*|root cause|compare|pattern|fix (?:it|this)|next steps?|meaning"
    r"|cum (?:se|sa|pot|repar|verific|rezolv|as|ar)\w*|de ce|ce (?:sa|pot|trebuie|inseamna|fac|cauz\w*|poate|e\b|este|verific)|din ce cauza|explica\w*|analizeaza|recomand\w*|sfat\w*|ajuta-?ma|se poate"
    r"|как|почему|что (?:делать|значит|проверить|может|означает)|объясни\w*|посоветуй|por ?que|como|que (?:hago|hacer|significa|puede|debo|reviso)|explica\w*|recomiend\w*)\b")
_REFERS_RE = re.compile(r"\b(?:for it|for this|for that|about it|on it|it|its|this (?:one|unit|truck|trailer|reefer|case)|that (?:one|unit|truck|trailer|reefer|case)|same (?:one|unit|truck|trailer|reefer|issue|problem)|them|those|(?:most recent|latest|last|first|newest) one|sure"
                        r"|(?:unitatea|camionul|remorca|cazul) (?:asta|ast[au]|acesta|aceasta|respectiv\w*)|(?:pentru|la|despre|pe) (?:asta|el|ea|acesta|aceasta)|acestea|astea|aceeasi|acelasi|ultimul|ultima|(?:этот|этого|этому|этом|тот|того|нему|него|нем|ней|них|этих)|(?:ese|esa|este|esta|esos|esas) ?(?:unidad|camion|remolque|caso)?|el mismo|la misma)\b")
_REFINES_RE = re.compile(r"^(?:(?:ok|okay|no|nu|нет)[ ,.]*)?(?:and|only|just|but|i said|i meant?|also|what about|now|only the|si|doar|numai|dar|am (?:zis|spus)|acum|а|и|только|я сказал\w*|y|solo|pero|dije)\b")
_MINE_RE = re.compile(rf"\b(?:my (?:own )?(?:(?:open|unresolved|active|closed|recent|latest|last|pending) )*(?:\d+ )?{_CASE}|mine|assigned to me|{_CASE} (?:mele|mei|mea)|ale mele|мои\w* (?:открыт\w* )?{_CASE}|mis (?:ultimos )?{_CASE})\b")
_HANDOVER_RE = re.compile(r"\b(?:shift )?hand ?over\b|\bpredare\w* (?:de )?(?:tur\w*|schimb\w*)|\bсдач\w* смен\w*|\bcambio de turno\b|\bentrega de turno\b")
_NEWEST_ONE_RE = re.compile(r"\b(?:most recent|latest|last|newest) (?:one|case|record|issue)\b|\bultimul caz\b|\bпоследний кейс\b|\bultimo caso\b")
_STOP = set("""the and for with this that what from have has was were please help similar case cases issue issues problem problems maintenance repair repairs all any some more many much most top
of in on at to by an is are be been do does did me my you your we our they their he she it its or not no yes ok okay hey hi hello thanks sure just only also than then there here now about into out off up
related else other others another general different whole across fleet kurtex database history historical previous past today day days week weeks month months year unit units truck trucks trailer trailers reefer reefers
recent recently latest last newest current currently first one ones said say mean meant want need would could can should will which who when where how why tell show find list give check search look pull get know see
driver group shop agent number numbers date time times include flag missing information references follow followups prepare
si sau de la cu din pe in un una unei unui cel cea cei cele ce cum care unde cand pentru despre ale al ai mai sunt este e am ai au avem aveti fost fi va vreau as imi mi-l dau dai te rog rogu multumesc mersi nu da toate toti tot toata orice alte alta altele similare asemanatoare avut
problema probleme problemele reparatie reparatii reparatiile flota istoric istoricul arata gaseste cauta lista verifica recente ultimele acum doar numai zile zi saptamana luna sa se ma ne va le il ii o i a la
и в во на по с со у за от до из для о об про не но а или что это как где когда кто какой какие какая мне нам все всех есть был были была будет покажи найди дай пожалуйста последние проблема проблемы проблемой ремонт история парк машина машины
el la los las un una unos unas de del al en con por para que cual cuales y o es son esta estan hay me mi tu su muestra busca dame lista todos todas ultimos ultimas recientes caso casos problema problemas reparacion historial flota
with without find cases""".split())
_REFILL = re.compile(r"[a-zа-я0-9][\w'-]*")


def topics_in(text):
    """Problems named in a text, the most specific ones only."""
    text = fold(text)
    found = [key for key, rx in _TOPIC_RES.items() if rx.search(text)]
    if "air_leak" in found and "air_bag" in found and not re.search(r"air ?bag|suspens|pern|подуш", text):
        found.remove("air_bag")
    # "ulei" in an oil change and "wheel" in "fifth wheel" are parts of the longer name.
    for whole, part in (("service", "oil"), ("landing_gear", "wheel"), ("wipers", "glass"), ("check_engine", "lights")):
        if whole in found and part in found and not _TOPIC_RES[part].search(_TOPIC_RES[whole].sub(" ", text)):
            found.remove(part)
    if "tire" in found and "air_leak" in found and re.search(r"t[iy]res? (?:is |are |has |have )?(?:los\w+|leak\w+|low)", text) and not re.search(_AIR_PART, text):
        found.remove("air_leak")
    return found


def topic_name(key, lang="en"):
    names = TOPICS[key][0]
    return names[LANGS.index(lang) if lang in LANGS else 0]


def _case_problem(case):
    report = case.get("report_data") if isinstance(case.get("report_data"), dict) else {}
    return " . ".join(str(v) for v in (case.get("issue_text"), report.get("issue"), report.get("problem"),
                                       re.sub(r"(?i)^\s*#repairs\b[\s:,-]*", "", str(case.get("description") or ""))) if v)


def _case_rest(case):
    return " . ".join(str(case.get(k) or "") for k in ("notes", "resolution", "solution", "close_notes", "closing_notes", "resolution_notes", "shop_info", "location",
                                                        "report_driver", "driver_name", "group_name", "agent_name"))


class Index:
    """The searchable text of every case, prepared once and reused until the cases change."""
    _last = (None, None)

    def __init__(self, cases):
        self.rows = [(case, fold(_case_problem(case)), fold(_case_rest(case))) for case in cases]
        self.topics = [(set(topics_in(problem)), rest) for _, problem, rest in self.rows]
        self.units = {fold(case.get("unit_number")) for case in cases if str(case.get("unit_number") or "").strip()}
        self.words = {w for _, problem, rest in self.rows for w in _REFILL.findall(problem + " " + rest) if len(w) > 2}

    @classmethod
    def of(cls, cases):
        key = (len(cases), hash(tuple((c.get("id"), c.get("issue_text"), c.get("description"), c.get("notes"), c.get("status"), c.get("unit_number"), c.get("agent_name")) if isinstance(c.get("id"), str) else id(c) for c in cases)))
        if cls._last[0] != key:
            cls._last = (key, cls(cases))
        index = cls._last[1]
        # Same text, but the caller's own case objects.
        index.rows = [(case, problem, rest) for case, (_, problem, rest) in zip(cases, index.rows)]
        return index


def _known_word(word, words):
    """The word as the cases write it, also with a small typo or another ending. '' when no case uses it."""
    if word in words:
        return word
    if len(word) >= 5:
        stem = word[:max(4, len(word) - 2)]
        if any(w.startswith(stem) for w in words):
            return stem
        close = get_close_matches(word, words, 1, .84)
        if close:
            return close[0]
    return ""


def _parse(message, index, today):
    text = fold(message)
    plan = {"kind": "advice", "units": [], "exclude": [], "topics": [], "words": [], "unknown": [], "count": 0, "status": "", "vehicle": "",
            "since": "", "until": "", "period": "", "mine": bool(_MINE_RE.search(text)), "newest": False, "text": text}
    rest = _CODE_RE.sub(" ", text)
    for match in _NOT_UNIT_RE.finditer(rest):
        plan["exclude"].append(match[1])
    rest = _NOT_UNIT_RE.sub(" ", rest)
    span = _SPAN_RE.search(rest)
    if span:
        days = int(span[1]) * _DAYS[span[2]]
        plan.update(since=(today - timedelta(days=min(days, 3650) - 1)).isoformat(), period="days:" + str(days))
        rest = rest[:span.start()] + " " + rest[span.end():]
    else:
        for name, rx in _PERIODS:
            if re.search(rx, rest):
                start, end = {"today": (today, today), "yesterday": (today - timedelta(1), today - timedelta(1)), "week": (today - timedelta(6), today),
                              "month": (today.replace(day=1), today), "last_month": ((today.replace(day=1) - timedelta(1)).replace(day=1), today.replace(day=1) - timedelta(1))}[name]
                plan.update(since=start.isoformat(), until=end.isoformat(), period=name)
                rest = re.sub(rx, " ", rest)
                break
    for match in _UNIT_RE.finditer(rest):
        plan["units"].append(match[1])
    rest = _UNIT_RE.sub(" ", rest)
    # How many: a small number right next to "cases" or "recent". Anything else with a digit may be a unit.
    many = re.search(rf"\b(\d{{1,2}})\s+(?:(?:cele mai|mas|самых|de|din|open|active|closed|similar|fleet|more|top)\s+)*(?:{_RECENT}\s+)?(?:\w+\s+){{0,3}}?{_CASE}\b|\b(\d{{1,2}})\s+(?:cele mai\s+)?{_RECENT}\b|\b(?:{_RECENT}|top|only|just|doar|только|solo)\s+(\d{{1,2}})\b", rest)
    if many:
        plan["count"] = int(next(g for g in many.groups() if g))
        number = str(plan["count"])
        rest = re.sub(rf"\b0?{number}\b", " ", rest, count=1)
    for word in re.findall(r"\b[a-z]{0,4}-?\d[a-z0-9-]{0,9}\b", rest):
        if word in index.units and len(word) > 1:
            plan["units"].append(word)
            rest = re.sub(rf"\b{re.escape(word)}\b", " ", rest)
    plan["units"] = [u for u in dict.fromkeys(plan["units"]) if u not in plan["exclude"]]
    plan["topics"] = topics_in(rest)
    has_case, has_recent = bool(re.search(rf"\b{_CASE}\b", rest)), bool(re.search(rf"\b{_RECENT}\b", rest))
    left = rest
    for key in plan["topics"]:
        left = _TOPIC_RES[key].sub(" ", left)
    if _OPEN_RE.search(left) and not _DONE_RE.search(re.sub(r"not (?:done|closed|fixed)", " ", left)):
        plan["status"] = "open"
    elif _DONE_RE.search(left) and not _OPEN_RE.search(left):
        plan["status"] = "done"
    for name, rx in _VEHICLES:
        if re.search(rx, left):
            plan["vehicle"] = name if not plan["vehicle"] else ""
            left = re.sub(rx, " ", left)
    for rx in (rf"\b{_CASE}\b", rf"\b{_RECENT}\b", _OPEN_RE, _DONE_RE, _MANY_RE, _SHOW_RE, _ADVICE_RE, _REFERS_RE, _REFINES_RE, _MINE_RE, _HANDOVER_RE):
        left = re.sub(rx, " ", left)
    for word in dict.fromkeys(_REFILL.findall(left)):
        if len(word) < 3 or word in _STOP or word.isdigit():
            continue
        known = _known_word(word, index.words)
        plan["words" if known else "unknown"].append(known or word)
    words = len(text.split())
    subject = bool(plan["units"] or plan["topics"] or plan["words"] or plan["vehicle"])
    if _HANDOVER_RE.search(text):
        plan.update(kind="list", handover=True, mine=True, status="open", topics=[], words=[], unknown=[], vehicle="")
    elif _ADVICE_RE.search(text) and not (plan["count"] and has_case) and not _MANY_RE.search(text) and not (_NEWEST_ONE_RE.search(text) and words <= 12):
        plan["kind"] = "advice"
    elif words > 24:
        plan["kind"] = "advice"
    elif _MANY_RE.search(text) and (has_case or subject):
        plan["kind"] = "count"
    elif _NEWEST_ONE_RE.search(text):
        plan.update(kind="list", newest=True, count=plan["count"] or 1)
    elif has_case or plan["count"] or plan["exclude"] or (_SHOW_RE.search(text) and subject and words <= 8 and not _CODE_RE.search(text)) or (plan["units"] and not plan["topics"] and not plan["words"] and not plan["unknown"]):
        plan["kind"] = "list"
    elif has_recent and subject and not _CODE_RE.search(text):
        plan["kind"] = "list"
    plan["refers"] = bool(_REFERS_RE.search(text))
    plan["refines"] = bool(_REFINES_RE.search(text)) and words <= 10
    return plan


def understand(message, earlier=(), cases=(), today=None):
    """The plan for this message. `earlier` holds only what the person wrote before, oldest first."""
    index = Index.of(list(cases))
    today = today or date.today()
    plan = _parse(message, index, today)
    earlier = [t for t in earlier if str(t or "").strip()][-4:]
    bare = not (plan["units"] or plan["topics"] or plan["words"])
    if earlier and not plan["units"] and (plan["refers"] or (plan["refines"] and bare)):
        before = understand(earlier[-1], earlier[:-1], cases, today)
        plan["units"] = [u for u in before["units"] if u not in plan["exclude"]]
        for key in ("exclude", "topics", "words", "vehicle"):
            if bare and not plan[key]:
                plan[key] = before[key]
        if plan["refines"] and bare:
            for key in ("status", "since", "until", "period"):
                plan[key] = plan[key] or before[key]
            if before["kind"] in ("list", "count") and plan["kind"] == "advice" and not _ADVICE_RE.search(plan["text"]):
                plan["kind"] = before["kind"]
        elif plan["kind"] == "list" and re.search(rf"\b{_CASE}\b", plan["text"]) and plan["units"]:
            plan["topics"], plan["words"] = [], []  # "5 recent cases for it" is about the unit
    return plan


def apply_model(plan, data, own_words):
    """Fill in what the word lists missed from a model's reading of the message. Units must be in the person's own words."""
    if not isinstance(data, dict):
        return plan
    own = fold(own_words)
    plan = dict(plan, unknown=[])
    topics = [t for t in data.get("topics") or [] if t in TOPICS]
    plan["topics"] = list(dict.fromkeys(plan["topics"] + topics))
    plan["words"] = list(dict.fromkeys(plan["words"] + ([] if topics else [fold(w) for w in (data.get("words") or [])[:3] if isinstance(w, str) and 2 < len(w) < 30])))
    for unit in data.get("units") or []:
        unit = fold(unit)
        if unit and re.search(r"\d", unit) and re.search(rf"\b{re.escape(unit)}\b", own) and unit not in plan["units"] + plan["exclude"]:
            plan["units"] = plan["units"] + [unit]
    if data.get("kind") in ("list", "count", "advice"):
        plan["kind"] = data["kind"]
    return plan


def find(plan, cases, is_open=None, local_date=None, me=None):
    """Cases that match every part of the plan, newest first."""
    cases = list(cases)
    index = Index.of(cases)
    first, second = [], []
    wanted = set(plan["topics"])
    for (case, problem, rest), (topics, _) in zip(index.rows, index.topics):
        unit = fold(case.get("unit_number"))
        if (plan["units"] and unit not in plan["units"]) or unit in plan["exclude"]:
            continue
        if plan["vehicle"] and str(case.get("vehicle_type") or "").strip().lower() != plan["vehicle"]:
            continue
        if plan["status"] and is_open and is_open(case) != (plan["status"] == "open"):
            continue
        if plan["since"] or plan["until"]:
            day = local_date(case) if local_date else str(case.get("opened_at") or "")[:10]
            if not day or (plan["since"] and day < plan["since"]) or (plan["until"] and day > plan["until"]):
                continue
        if plan["mine"] and me and not me(case):
            continue
        everything = problem + " " + rest
        if any(not re.search(rf"\b{re.escape(w)}", everything) for w in plan["words"]):
            continue
        if wanted <= topics:
            first.append(case)
        elif wanted and all(t in topics or _TOPIC_RES[t].search(rest) for t in wanted):
            second.append(case)
    when = lambda c: str(c.get("opened_at") or "")
    # Notes can mention a problem in passing, so they only count when no case is about it.
    return sorted(first or second, key=when, reverse=True)


def similar(query, cases, limit=8, fixed=None):
    """Cases with the same problem as a longer description, best evidence first. [] when the text names no known problem."""
    wanted = set(topics_in(query))
    if not wanted:
        return []
    index = Index.of(list(cases))
    words = {w for w in _REFILL.findall(fold(query)) if len(w) > 3 and w not in _STOP}
    ranked = []
    for (case, problem, _), (topics, _) in zip(index.rows, index.topics):
        shared = wanted & topics
        if shared:
            ranked.append((len(shared) / len(wanted), bool(fixed and fixed(case)), len(words & set(_REFILL.findall(problem))), str(case.get("opened_at") or ""), id(case), case))
    ranked.sort(key=lambda r: r[:5], reverse=True)
    best = ranked[0][0] if ranked else 0
    return [r[-1] for r in ranked if r[0] >= best / 2][:limit]
