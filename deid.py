"""Mandatory local de-identification / pseudonymization boundary for outbound AI payloads.

Stage 0 privacy/egress control. Every external AI request MUST pass through
`prepare_outbound()` before bytes leave the machine, and the single sanctioned
transport boundary `ai_provider.chat_completion()` calls it exactly once per
outbound request. Callers MUST pass raw local content to `chat_completion()`;
pre-sanitizing and then handing the result to `chat_completion()` double-shifts
dates (shifting is intentionally NOT idempotent) and double-pseudonymizes.

Design goals (TASK-005):
- Local/offline detection only. No third-party NER/API calls. Deterministic
  Russian/English pattern recognition plus HMAC-based stable pseudonyms.
- Fail closed: any sanitizer error, prohibited raw attachment (bytes / NUL /
  binary-looking content / multimodal list content), or a high-confidence
  identifier that cannot be safely redacted blocks the outbound request. There
  is no "send original anyway" fallback.
- Preserve clinical meaning: medical terms, symptoms, diagnoses, medication
  names, dosages, units, lab values, reference ranges and clinically meaningful
  chronology/order are kept. Identifiers are replaced with stable pseudonyms
  ([PATIENT_1], [DOCTOR_1], [FACILITY_1], [PHONE_1], [EMAIL_1], [ADDRESS_1],
  [DOB_1], [ID_1], [DATE_1], [URL_1]) rather than deleted, so relationships
  survive. Dates are consistently shifted (per scope) to preserve intervals and
  order; unparseable dates become generalized placeholders.
- The pseudonym key NEVER leaves the machine and is never included in the
  outbound payload or the redaction summary.
- The redaction summary contains counts/categories only, never original values.

Secrets (Stage 0.1):
- `provision_local_secret()` resolves a persistent local secret: operator env
  var, operator key file, or a generate-once key file with strict permissions
  (0600 file / 0700 parent). An existing key is NEVER silently rotated; a
  malformed existing key fails closed. This keeps pseudonyms stable across
  process restarts.
- The trace protection key is provisioned the same way (see ai_trace_log).

Honest limitations (documented, not hidden):
- Name detection is label-anchored plus conservative strong-signal heuristics
  (known given names and common Russian/English surname endings, including
  common inflections). A single unlabeled capitalized word that is not name-like
  survives, so clinical prose is preserved. Residual false negatives remain for
  novel/rare names; false positives are rare by construction.
- Rare conditions, exact ages, small populations and combinations of facts can
  still be re-identifying. This is pseudonymization, not mathematically
  guaranteed anonymity.
- Pattern-based detectors have false negatives (novel formats) and rare false
  positives.
"""
import hashlib
import hmac
import os
import re
import secrets
import stat
import threading
from datetime import date, timedelta
from pathlib import Path

_PSEUDONYM_KEY = None
_PSEUDONYM_KEY_SOURCE = None
_KEY_LOCK = threading.Lock()

# Test-visible exactly-once counter: every successful `prepare_outbound()` pass
# increments this. The single transport boundary `ai_provider.chat_completion()`
# must produce exactly one increment per outbound request; caller pre-sanitization
# would show up as extra increments and is forbidden (no spoofable bypass marker
# exists anywhere on the path).
_OUTBOUND_INVOCATIONS = 0


def reset_outbound_counter():
    global _OUTBOUND_INVOCATIONS
    _OUTBOUND_INVOCATIONS = 0


def outbound_counter():
    return _OUTBOUND_INVOCATIONS

CAT_PATIENT = "PATIENT"
CAT_DOCTOR = "DOCTOR"
CAT_FACILITY = "FACILITY"
CAT_PHONE = "PHONE"
CAT_EMAIL = "EMAIL"
CAT_ADDRESS = "ADDRESS"
CAT_DOB = "DOB"
CAT_ID = "ID"
CAT_DATE = "DATE"
CAT_URL = "URL"

MAX_CONTENT_CHARS = 200000
MAX_NONPRINTABLE_RATIO = 0.10

_MEDICAL_DENY = {
    "гемоглобин", "ферритин", "лейкоцит", "лейкоциты", "эритроцит", "эритроциты",
    "тромбоцит", "тромбоциты", "гематокрит", "билирубин", "креатинин", "анализ",
    "анализы", "моча", "кровь", "узи", "экг", "мрт", "кт", "флюорограф", "рентген",
    "врач", "врачи", "лечение", "диагноз", "симптом", "лекарство", "препарат",
    "доза", "дозировка", "мг", "мл", "ммоль", "г/л", "единица", "норма", "референс",
    "год", "лет", "месяц", "неделя", "день", "пациент", "документ", "архив",
    "семья", "утро", "вечер", "сегодня", "завтра", "вчера", "пример", "вопрос",
    "ответ", "раздел", "пункт", "секция", "примечание", "приложение",
    "парацетамол", "ибупрофен", "амоксициллин", "аспирин", "витамин", "железо",
    "глюкоза", "инсулин", "давление", "пульс", "температура", "рост", "вес",
    "файл", "скан", "ocr", "текст", "имя", "шампунь", "голова", "кровь",
    "приём", "прием", "осмотр", "жалоба", "назначение", "рецепт", "полис",
    "карта", "номер", "дата", "пришёл", "пришел", "пришла", "пришли",
    "живёт", "живет", "город", "страна", "улица", "больница", "клиника",
    "приём", "результат", "значение", "единица", "терапия", "обследование",
    # Inflections/plurals of the same clinical vocabulary, kept out of name
    # detection so "Анализов"/"Назначений" style prose is never pseudonymized.
    "анализов", "анализы", "приёмов", "приемов", "осмотров", "жалоб", "назначений", "рецептов",
    "полисов", "карт", "номера", "номеров", "результатов", "значений", "единиц", "терапий",
    "обследований", "симптомов", "диагнозов", "лекарств", "препаратов", "дозировок", "дозы",
    "пациентов", "пациентка", "пациентки", "докторов", "врачей", "врачам", "родственников",
    "матери", "отца", "ребёнка", "ребенка", "детей", "анализу", "анализе", "приёме", "приеме",
    "сегодняшний", "вчерашний", "гемоглобина", "ферритина", "лейкоцитов", "эритроцитов",
    "тромбоцитов", "билирубина", "креатинина", "глюкозы", "инсулина", "витамина", "железа",
    "температуры", "давления", "пульса", "роста", "веса", "документов", "текстов", "файлов",
    "сканов", "разделов", "пунктов", "примечаний", "секций", "примеров", "недель", "месяцев",
    "дней", "утра", "вечера", "утром", "вечером",
    # Clinical/support vocabulary whose endings overlap common surname suffixes.
    "адреналин", "норадреналин", "дофамин", "серотонин", "гистамин", "мелатонин",
    "карнитин", "креатин", "холестерин", "трансферрин", "миоглобин", "фибрин",
    "протромбин", "тропонин", "тироксин", "трийодтиронин", "интерлейкин", "метформин",
    "азитромицин", "кларитромицин", "доксициклин", "пенициллин", "стрептомицин",
    "ванкомицин", "левофлоксацин", "ципрофлоксацин", "гепарин", "варфарин", "дигоксин",
    "амлодипин", "аторвастатин", "розувастатин", "симвастатин", "кофеин", "никотин",
    "глобулин", "иммуноглобулин", "протеин", "токсин", "антитоксин",
    "очагов", "покров", "остов", "остров", "здоров",
    # Russian nouns/adjectives that collide with -ова/-ову/-ину/-ина/-ко/etc.
    "голова", "голову", "голове", "основа", "основу", "основе", "корова", "корову",
    "корове", "подкова", "подкову", "подкове", "обнова", "обнову", "обнове", "окова",
    "окову", "окове", "молоко", "яблоко", "облако", "медицина", "медицину", "медицине",
    "спина", "спину", "спине", "машина", "машину", "машине", "причина", "причину",
    "причине", "картина", "картину", "картине", "витрина", "витрину", "витрине",
    "величина", "величину", "величине", "глубина", "глубину", "глубине", "дисциплина",
    "дисциплину", "дисциплине", "женщина", "женщину", "женщине", "мужчина", "мужчину",
    "мужчине", "тишина", "тишину", "тишине", "ангина", "ангину", "ангине", "пружина",
    "пружину", "пружине", "верхних", "нижних", "других", "прочих",
    "здоровым", "готовым", "розовым", "бордовым", "фиолетовым", "коричневым",
    "лиловым", "багровым", "деловым", "суровым", "правовым", "годовым", "мировым",
    "часовым", "бытовым", "передовым", "рядовым", "боевым",
    # English clinical/prose vocabulary that ends in a surname-like suffix.
    "protein", "ferritin", "bilirubin", "heparin", "serotonin", "melatonin", "statin",
    "penicillin", "amoxicillin", "metformin", "toxin", "antitoxin", "creatinine",
    "angina", "retina", "vagina", "person", "reason", "season", "poison", "comparison",
    "lesson", "prison", "origin", "margin", "begin", "certain", "train", "brain",
    "grain", "domain", "explain", "obtain", "contain", "again", "remain", "plain",
    "stain", "chain", "mountain", "captain", "villain", "bargain", "sustain",
    "maintain", "entertain", "within", "skin", "human", "woman", "island",
    "skeleton", "cotton", "afford", "oxford", "skeleton", "cotton",
    # Russian drug/prose words ending in surname-like suffixes.
    "поливитамин", "поливитамина", "поливитамином", "поливитамины",
    "готов", "готова", "готово", "готовы", "нов", "нова", "ново", "новы",
    "прав", "права", "право", "правы", "здоров", "здорова", "здорово", "здоровы",
    # Common drugs/cities that otherwise collide with surname endings.
    "цефтриаксон", "цефалексин", "цефазолин", "фурацилин", "панкреатин",
    "эуфиллин", "папаверин", "дротаверин", "баралгин", "пенталгин",
    "ремантадин", "ингавирин", "фурагин", "фитолизин", "дюспаталин",
    "диосмин", "троксерутин", "аскорутин", "рутин", "триметазидин",
    "рибоксин", "панангин", "цитофлавин", "актовегин", "кортексин",
    "кларитин", "кестин", "диазолин", "парлазин",
    "петербург", "санкт-петербург", "екатеринбург", "оренбург",
    "петропавловск", "новгород", "нижний",
    # Russian clinical adjectives / common prose that collide with surname
    # endings after case-folding, or may appear after weak name labels.
    "острый", "острая", "острое", "острые", "острого", "острой", "острых",
    "хронический", "хроническая", "хроническое", "хронические", "хронического",
    "хронической", "хронических", "аллергический", "аллергическая", "аллергическое",
    "аллергические", "аллергического", "аллергической", "аллергических",
    "клинический", "клиническая", "клиническое", "клинические", "клинического",
    "клинической", "клинических", "клиническую", "клиническую", "городской",
    "городская", "городское", "городские", "городского", "городской", "городскую",
    "заключение", "заключения", "заключению", "заключением", "заключении",
    "госпитализация", "госпитализации", "госпитализацию", "госпитализацией",
    "диагноз", "диагнозы", "диагноза", "диагнозу", "диагнозом", "диагнозе",
    "бронхит", "бронхита", "бронхитом", "бронхите", "гастрит", "гастрита",
    "гастритом", "гастрите", "ринит", "ринита", "ринитом", "рините",
    "фарингит", "фарингита", "тонзиллит", "тонзиллита", "пиелонефрит",
    "пиелонефрита", "анемия", "анемии", "анемию", "анемией", "астма", "астмы",
    "астме", "астму", "астмой", "пневмония", "пневмонии", "пневмонию",
    "пневмонией", "орви", "грипп", "гриппа", "гриппом", "инфекция", "инфекции",
    "инфекцию", "инфекцией", "вирус", "вируса", "вирусом", "кашель", "кашля",
    "кашлем", "насморк", "насморка", "насморком", "боль", "боли", "болью",
    "температура", "температуры", "температурой", "давление", "давления",
    "давлением", "жалоба", "жалобы", "жалоб", "жалобу", "жалобой", "анамнез",
    "анамнеза", "анамнезом", "анамнезе", "осмотр", "осмотра", "осмотром",
    "осмотре", "лечение", "лечения", "лечением", "лечении", "терапия",
    "терапии", "терапию", "терапией", "назначение", "назначения",
    "назначением", "назначении", "рекомендация", "рекомендации",
    "рекомендацию", "рекомендацией", "рекомендовано", "показатель",
    "показатели", "показателей", "показателя", "показателем", "значение",
    "значения", "значений", "значением", "результат", "результата",
    "результаты", "результатом", "анализ", "анализа", "анализом", "анализе",
    "исследование", "исследования", "исследований", "исследованием",
    "обследование", "обследования", "обследований", "обследованием",
    "консультация", "консультации", "консультацию", "консультацией",
    "направление", "направления", "направлением", "выписка", "выписки",
    "выписку", "выпиской", "карта", "карты", "карту", "картой", "история",
    "истории", "историю", "историей", "ребёнок", "ребенок", "ребёнка",
    "ребенка", "ребёнку", "ребенку", "ребёнком", "ребенком", "мама", "мамы",
    "маме", "маму", "мамой", "папа", "папы", "папе", "папу", "папой",
    "врач", "врача", "врачу", "врачом", "враче", "доктор", "доктора",
    "доктору", "доктором", "докторе", "пациент", "пациента", "пациенту",
    "пациентом", "пациенте", "пациентка", "пациентки", "пациентке",
    "пациентку", "пациенткой", "родственник", "родственника", "родственнику",
    "родственником", "родственнике", "мать", "матери", "матерью", "отец",
    "отца", "отцу", "отцом", "отце", "москва", "москвы", "москве", "москву",
    "москвой", "россия", "россии", "россию", "россией", "ленина", "ленин",
    "ленину", "лениным", "октябрь", "октября", "октябрю", "октябрём",
    "октябре", "ноябрь", "ноября", "ноябрю", "ноябрём", "ноябре", "декабрь",
    "декабря", "декабрю", "декабрём", "декабре", "январь", "января", "январю",
    "январём", "январе", "февраль", "февраля", "февралю", "февралём",
    "феврале", "март", "марта", "марту", "мартом", "марте", "апрель",
    "апреля", "апрелю", "апрелем", "апреле", "май", "мая", "маю", "маем",
    "мае", "июнь", "июня", "июню", "июнем", "июне", "июль", "июля", "июлю",
    "июлем", "июле", "август", "августа", "августу", "августом", "августе",
    "сентябрь", "сентября", "сентябрю", "сентябрём", "сентябре",
    "понедельник", "вторник", "среда", "среды", "среду", "средой", "четверг",
    "пятница", "пятницы", "пятницу", "пятницей", "суббота", "субботы",
    "субботу", "субботой", "воскресенье", "воскресенья", "воскресенье",
    "поликлиника", "поликлиники", "поликлинику", "поликлиникой", "больница",
    "больницы", "больницу", "больницей", "аптека", "аптеки", "аптеку",
    "аптекой", "лаборатория", "лаборатории", "лабораторию", "лабораторией",
    "исследование", "наблюдение", "наблюдения", "динамика", "динамики",
    "динамику", "динамикой", "сравнение", "сравнения", "сравнению",
    "сравнением", "сравнении", "опрос", "опроса", "опросом", "беседа",
    "беседы", "беседу", "беседой", "состояние", "состояния", "состоянию",
    "состоянием", "состоянии", "самочувствие", "самочувствия", "здоровье",
    "здоровья", "здоровью", "здоровьем", "болезнь", "болезни", "болезнью",
    "симптом", "симптома", "симптомы", "симптомов", "симптомом",
    "лекарство", "лекарства", "лекарством", "препарат", "препарата",
    "препараты", "препаратом", "доза", "дозы", "дозу", "дозой", "дозировка",
    "дозировки", "дозировку", "дозировкой", "таблетка", "таблетки",
    "таблетку", "таблеткой", "капсула", "капсулы", "капсулу", "капсулой",
    "сироп", "сиропа", "сиропом", "раствор", "раствора", "раствором",
    "инъекция", "инъекции", "инъекцию", "инъекцией", "укол", "укола",
    "уколом", "прививка", "прививки", "прививку", "прививкой", "вакцина",
    "вакцины", "вакцину", "вакциной", "вакцинация", "вакцинации",
    "вакцинацию", "вакцинацией",
    # Extra drugs/prose likely to collide with Russian/English surname suffixes.
    "анальгин", "лоратадин", "цетиризин", "ксетиризин", "левоцетиризин",
    "дезлоратадин", "хлоропирамин", "супрастин", "тавегил", "димедрол",
    "фенилэфрин", "ксилометазолин", "оксиметазолин", "нафтизин", "бромгексин",
    "амброксол", "ацетилцистеин", "эритромицин", "метронидазол", "панкреатин",
    "бифидумбактерин", "лактобактерин", "йодомарин", "магне", "магний",
    "кальций", "калия", "кали", "натрия", "хлорид", "сульфат", "фосфат",
    "цитрат", "глюконат", "аскорбин", "токоферол", "ретинол", "мелатонин",
    "мелатонина", "мелатонином", "креатин", "креатина", "креатином",
    "протеин", "протеина", "протеином", "гемоглобин", "гемоглобина",
    "гемоглобином", "ферритин", "ферритина", "ферритином", "билирубин",
    "билирубина", "билирубином", "креатинин", "креатинина", "креатинином",
    "холестерин", "холестерина", "холестерином", "триглицерид",
    "триглицериды", "триглицеридов", "альбумин", "альбумина", "альбумином",
    "фибриноген", "фибриногена", "глобулин", "глобулина", "иммуноглобулин",
    "лактат", "лактата", "лактатом", "пируват", "пирувата", "гормон",
    "гормона", "гормоном", "гормоны", "фермент", "фермента", "ферментом",
    "ферменты", "витамин", "витамина", "витамином", "витамины", "минерал",
    "минерала", "минералом", "микроэлемент", "микроэлемента", "антибиотик",
    "антибиотика", "антибиотиком", "антибиотики", "пробиотик", "пробиотика",
    "пробиотиком", "сорбент", "сорбента", "иммуномодулятор",
    "антигистамин", "антигистамина", "антигистамином", "муколитик",
    "муколитика", "муколитиком", "бронхолитик", "бронхолитика",
    "бронхолитиком", "спазмолитик", "спазмолитика", "обезболивающее",
    "жаропонижающее", "противовоспалительное", "антисептик", "антисептика",
    "антисептиком", "перекись", "перекиси", "перекисью", "йод", "йода",
    "йодом", "зелёнка", "зеленка", "мазь", "мази", "мазью", "крем", "крема",
    "кремом", "гель", "геля", "гелем", "спрей", "спрея", "спреем",
    "ингалятор", "ингалятора", "ингалятором", "небулайзер", "небулайзера",
    "небулайзером", "тонометр", "тонометра", "тонометром", "термометр",
    "термометра", "термометром", "глюкометр", "глюкометра", "глюкометром",
    # Common adverbs/nouns/adjectives that end in surname-like suffixes.
    "половина", "половину", "половине", "половиной", "здорова", "здорово",
    "готова", "готово", "готова", "нова", "ново", "права", "право", "лева",
    "слева", "справа", "далеко", "близко", "высоко", "низко", "легко",
    "редко", "ярко", "мелко", "крепко", "жарко", "карман", "кармана",
    "карманом", "туман", "тумана", "туманом", "обман", "обмана", "обманом",
    "банан", "банана", "бананом", "один",
    "одна", "одно", "одни", "одного", "одной", "одних", "вариант", "варианта",
    "вариантом", "организм", "организма", "организмом", "кабинет", "кабинета",
    "кабинетом", "институт", "института", "институтом", "университет",
    "университета", "университетом", "центр", "центра", "центром", "район",
    "района", "районом", "область", "области", "областью", "край", "края",
    "краем", "село", "села", "селом", "деревня", "деревни", "деревней",
    "улица", "улицы", "улицу", "улицей", "проспект", "проспекта",
    "проспектом", "переулок", "переулка", "переулком", "бульвар", "бульвара",
    "бульваром", "шоссе", "шоссе", "площадь", "площади", "площадью",
    "дом", "дома", "домом", "квартира", "квартиры", "квартиру", "квартирой",
    "корпус", "корпуса", "корпусом", "строение", "строения", "строением",
    "этаж", "этажа", "этажом", "офис", "офиса", "офисом", "кабинет",
    "телефон", "телефона", "телефоном", "почта", "почты", "почтой", "email",
    "адрес", "адреса", "адресом", "паспорт", "паспорта", "паспортом",
    "полис", "полиса", "полисом", "снилс", "снилса", "снилсом", "инн",
    "серия", "серии", "серию", "серией", "номер", "номера", "номером",
    "код", "кода", "кодом", "дата", "даты", "дату", "датой", "год", "года",
    "годом", "месяц", "месяца", "месяцем", "неделя", "недели", "неделю",
    "неделей", "сутки", "суток", "сутками", "час", "часа", "часом", "минута",
    "минуты", "минуту", "минутой", "секунда", "секунды", "секунду",
    "секундой", "утро", "утра", "утром", "день", "дня", "днем", "днём",
    "вечер", "вечера", "вечером", "ночь", "ночи", "ночью", "сегодня",
    "вчера", "завтра", "сейчас", "потом", "сначала", "затем", "далее",
    "также", "только", "очень", "много", "мало", "больше", "меньше",
    "лучше", "хуже", "выше", "ниже", "быстрее", "медленнее", "сильнее",
    "слабее", "чаще", "реже", "дольше", "короче", "старше", "младше",
    "примерно", "около", "почти", "всегда", "никогда", "иногда", "обычно",
    "возможно", "вероятно", "наверное", "конечно", "очевидно", "наглядно",
    "внимание", "примечание", "важно", "срочно", "планово", "повторно",
    "первично", "контрольно", "профилактически", "амбулаторно",
    "стационарно", "домашнее", "домашний", "домашняя", "домашние",
    "общий", "общая", "общее", "общие", "общего", "общей", "общих",
    "полный", "полная", "полное", "полные", "полного", "полной", "полных",
    "развёрнутый", "развернутый", "развёрнутая", "развернутая", "развернутые",
    "биохимический", "биохимическая", "биохимическое", "биохимические",
    "клинический", "клиническая", "клиническое", "клинические", "общеклинический",
    "общеклиническая", "общеклиническое", "общеклинические", "лабораторный",
    "лабораторная", "лабораторное", "лабораторные", "инструментальный",
    "инструментальная", "инструментальное", "инструментальные", "ультразвуковой",
    "ультразвуковая", "ультразвуковое", "ультразвуковые", "рентгенологический",
    "рентгенологическая", "рентгенологическое", "рентгенологические",
    "функциональный", "функциональная", "функциональное", "функциональные",
    "дифференциальный", "дифференциальная", "дифференциальное",
    "дифференциальные", "предварительный", "предварительная",
    "предварительное", "предварительные", "окончательный", "окончательная",
    "окончательное", "окончательные", "сопутствующий", "сопутствующая",
    "сопутствующее", "сопутствующие", "основной", "основная", "основное",
    "основные", "основного", "основной", "основных", "ведущий", "ведущая",
    "ведущее", "ведущие", "текущий", "текущая", "текущее", "текущие",
    "предыдущий", "предыдущая", "предыдущее", "предыдущие", "последний",
    "последняя", "последнее", "последние", "следующий", "следующая",
    "следующее", "следующие", "настоящий", "настоящая", "настоящее",
    "настоящие", "прошлый", "прошлая", "прошлое", "прошлые", "будущий",
    "будущая", "будущее", "будущие", "ранний", "ранняя", "раннее", "ранние",
    "поздний", "поздняя", "позднее", "поздние", "новый", "новая", "новое",
    "новые", "старый", "старая", "старое", "старые", "большой", "большая",
    "большое", "большие", "маленький", "маленькая", "маленькое", "маленькие",
    "высокий", "высокая", "высокое", "высокие", "низкий", "низкая", "низкое",
    "низкие", "нормальный", "нормальная", "нормальное", "нормальные",
    "повышенный", "повышенная", "повышенное", "повышенные", "пониженный",
    "пониженная", "пониженное", "пониженные", "умеренный", "умеренная",
    "умеренное", "умеренные", "незначительный", "незначительная",
    "незначительное", "незначительные", "выраженный", "выраженная",
    "выраженное", "выраженные", "стойкий", "стойкая", "стойкое", "стойкие",
    "временный", "временная", "временное", "временные", "постоянный",
    "постоянная", "постоянное", "постоянные", "эпизодический",
    "эпизодическая", "эпизодическое", "эпизодические", "регулярный",
    "регулярная", "регулярное", "регулярные", "однократный", "однократная",
    "однократное", "однократные", "многократный", "многократная",
    "многократное", "многократные", "ежедневный", "ежедневная",
    "ежедневное", "ежедневные", "утренний", "утренняя", "утреннее",
    "утренние", "вечерний", "вечерняя", "вечернее", "вечерние", "ночной",
    "ночная", "ночное", "ночные", "домашний", "домашняя", "домашнее",
    "домашние", "амбулаторный", "амбулаторная", "амбулаторное",
    "амбулаторные", "стационарный", "стационарная", "стационарное",
    "стационарные", "плановый", "плановая", "плановое", "плановые",
    "экстренный", "экстренная", "экстренное", "экстренные", "срочный",
    "срочная", "срочное", "срочные", "повторный", "повторная", "повторное",
    "повторные", "контрольный", "контрольная", "контрольное", "контрольные",
    "профилактический", "профилактическая", "профилактическое",
    "профилактические", "диспансерный", "диспансерная", "диспансерное",
    "диспансерные", "реабилитационный", "реабилитационная",
    "реабилитационное", "реабилитационные", "санаторный", "санаторная",
    "санаторное", "санаторные", "курсовой", "курсовая", "курсовое",
    "курсовые", "поддерживающий", "поддерживающая", "поддерживающее",
    "поддерживающие", "базисный", "базисная", "базисное", "базисные",
    "симптоматический", "симптоматическая", "симптоматическое",
    "симптоматические", "этиотропный", "этиотропная", "этиотропное",
    "этиотропные", "патогенетический", "патогенетическая",
    "патогенетическое", "патогенетические",
}
# Structural/prose words that must not be treated as unlabeled personal names.
_PROSE_DENY = _MEDICAL_DENY | {
    "текущий", "релевантный", "подходящий", "сохранённый", "общий", "семейный",
    "контекст", "память", "история", "реплик", "повтор", "вывод", "вступление",
    "пересказ", "специалист", "назначение", "заголовок", "название", "источник",
    "страница", "сообщение", "звонок", "созвон", "обращение", "поиск", "раздел",
    "карточка", "пациент", "клинический", "медицинский", "информационный",
    "помощник", "архив", "ответ", "вопрос", "документ", "документы", "текст",
    "раздел", "пункт", "примечание", "правило", "политика", "диалог", "реплика",
    "вернуть", "запрос", "контент", "секция", "пример", "неделя", "месяц",
    "осторожный", "краткий", "явный", "неизвестный", "факт", "гипотеза",
    "hospital", "clinic", "patient", "doctor", "physician", "relative", "mother",
    "father", "child", "name", "analysis", "blood", "urine", "diagnosis", "symptom",
    "treatment", "medication", "dose", "dosage", "mg", "ml", "mmol", "g/l", "unit",
    "norm", "reference", "year", "month", "week", "day", "today", "tomorrow",
    "yesterday", "question", "answer", "section", "note", "document", "text",
    "example", "family", "history", "memory", "context", "summary", "page",
    "record", "file", "scan", "ocr", "hemoglobin", "glucose", "insulin",
    "pressure", "pulse", "temperature", "weight", "height", "vitamin", "iron",
    "paracetamol", "ibuprofen", "amoxicillin", "aspirin", "test", "result",
    "value", "range", "level", "date", "time", "report", "finding", "symptoms",
    "condition", "disease", "medicine", "drugs", "lab", "labs", "value",
}
_DOSAGE_RE = re.compile(r"\d[\d.,]*\s*(?:мг|мл|г/л|ммоль|ед|%|мкг|g/dl|mg|ml)\b", re.I)


_MIN_SECRET_BYTES = 32
_MAX_SECRET_BYTES = 4096


def _validate_secret_bytes(raw, source):
    """Validate secret material without silently altering binary keys.

    Printable text key files may end with a single newline (for example from an
    operator `echo ... > key`). Binary keys are preserved verbatim. Empty,
    whitespace-only, too-short, or oversized material is rejected; nothing is
    silently truncated, stripped or replaced.
    """
    data = bytes(raw)
    # Preserve exact raw 32-byte keys verbatim (even if one byte is a newline);
    # trim a trailing newline only from longer printable text key files.
    if len(data) != 32 and data.endswith(b"\n") and all(0x20 <= byte <= 0x7E for byte in data.rstrip(b"\r\n")):
        data = data.rstrip(b"\r\n")
    if len(data) < _MIN_SECRET_BYTES:
        raise DeidentificationBlocked(
            f"{source} is malformed/too short; refusing to use or silently rotate it. "
            "Replace the secret explicitly to rotate."
        )
    if len(data) > _MAX_SECRET_BYTES:
        raise DeidentificationBlocked(f"{source} is malformed/too large; refusing to use it.")
    # Raw binary keys may legitimately contain control bytes. Reject only
    # clearly malformed material: whitespace-only or a single repeated byte.
    if all(byte in b" \t\r\n\v\f" for byte in data) or len(set(data)) == 1:
        raise DeidentificationBlocked(f"{source} is malformed (whitespace/trivial bytes only); refusing to use it.")
    return data


def _default_secret_dir():
    """Persistent, protected directory for locally held Stage 0 secrets.

    Never used for provider credentials. Created with 0700 when absent; an
    existing directory with unsafe permissions is NOT silently repaired (fail
    closed instead of degrading protection).
    """
    base = os.getenv("DEID_SECRET_DIR")
    candidate = Path(base) if base else Path.home() / ".config" / "medical-assistant"
    try:
        if candidate.is_symlink():
            raise DeidentificationBlocked(f"Secret directory {candidate} must not be a symlink; refusing.")
        if candidate.exists():
            if not candidate.is_dir():
                raise DeidentificationBlocked(f"Secret directory path {candidate} is not a directory; refusing.")
            return candidate
        candidate.mkdir(parents=True, mode=0o700, exist_ok=True)
        candidate.chmod(0o700)
        return candidate
    except DeidentificationBlocked:
        raise
    except Exception as exc:
        raise DeidentificationBlocked(f"Cannot create or protect secret directory {candidate}: {exc}") from exc


def _check_secret_path_safety(path):
    """Fail closed when a key file or its parent has unsafe permissions/mode."""
    path = Path(path)
    if path.parent.is_symlink():
        raise DeidentificationBlocked(f"Secret parent directory {path.parent} must not be a symlink; refusing.")
    try:
        parent_stat = path.parent.stat()
    except Exception as exc:
        raise DeidentificationBlocked(f"Secret parent directory {path.parent} is not usable: {exc}") from exc
    if not stat.S_ISDIR(parent_stat.st_mode):
        raise DeidentificationBlocked(f"Secret parent path {path.parent} is not a directory; refusing.")
    parent_mode = stat.S_IMODE(parent_stat.st_mode)
    if parent_mode != 0o700:
        raise DeidentificationBlocked(
            f"Secret parent directory {path.parent} has unsafe permissions {oct(parent_mode)}; "
            "expected 0700. Fix ownership/permissions explicitly (no silent ephemeral fallback)."
        )
    if parent_stat.st_uid != os.getuid():
        raise DeidentificationBlocked(f"Secret parent directory {path.parent} is not owned by the current user; refusing.")
    if path.is_symlink():
        raise DeidentificationBlocked(f"Secret file {path} must not be a symlink; refusing.")
    if path.exists():
        try:
            file_stat = path.stat()
        except Exception as exc:
            raise DeidentificationBlocked(f"Cannot inspect secret file {path}: {exc}") from exc
        if not stat.S_ISREG(file_stat.st_mode):
            raise DeidentificationBlocked(f"Secret path {path} is not a regular file; refusing.")
        file_mode = stat.S_IMODE(file_stat.st_mode)
        if file_mode != 0o600:
            raise DeidentificationBlocked(
                f"Secret file {path} has unsafe permissions {oct(file_mode)}; expected 0600. "
                "Fix permissions explicitly; refusing to read or silently rotate."
            )
        if file_stat.st_uid != os.getuid():
            raise DeidentificationBlocked(f"Secret file {path} is not owned by the current user; refusing.")


def _ensure_secret_parent(candidate_path):
    """Create a missing key parent with 0700; existing parents are validated, never repaired."""
    parent = candidate_path.parent
    if parent.is_symlink():
        raise DeidentificationBlocked(f"Secret parent directory {parent} must not be a symlink; refusing.")
    if parent.exists():
        return
    try:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        parent.chmod(0o700)
    except Exception as exc:
        raise DeidentificationBlocked(f"Cannot create or protect secret directory {parent}: {exc}") from exc


def _read_existing_secret(path):
    _check_secret_path_safety(path)
    try:
        data = path.read_bytes()
    except Exception as exc:
        raise DeidentificationBlocked(f"Existing secret file {path} is unreadable: {exc}") from exc
    return _validate_secret_bytes(data, f"Existing secret file {path}")


def _create_secret_file_atomically(candidate_path, key):
    """Persist a new key with 0600 permissions without ever overwriting an existing key."""
    tmp_path = candidate_path.parent / (
        f".{candidate_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        try:
            # Hard-link creation is atomic and fails if another process created the key first.
            os.link(tmp_path, candidate_path)
        except FileExistsError:
            return _read_existing_secret(candidate_path)
        except OSError as exc:
            raise DeidentificationBlocked(
                f"Cannot atomically persist local secret to {candidate_path}: {exc}. "
                "Refusing to use an ephemeral key."
            ) from exc
        return key
    except DeidentificationBlocked:
        raise
    except Exception as exc:
        raise DeidentificationBlocked(f"Cannot persist local secret to {candidate_path}: {exc}") from exc
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def provision_local_secret(env_name, file_env_name, default_filename, length=32, *, required=True):
    """Provision a persistent local secret for Stage 0 fail-closed use.

    `required` is accepted for backward compatibility but is intentionally
    ignored: provisioning is ALWAYS fail-closed. There is no ephemeral/process-
    random fallback even when a caller passes `required=False`.

    Resolution order (operator choice wins, then persistent file, then generate-once):
      1. `env_name` environment variable (operator-provided, never logged).
      2. `file_env_name` environment variable pointing at a key file.
      3. A default key file `<secret_dir>/<default_filename>`.

    Fail-closed and persistent:
    - An existing key file is NEVER silently rotated: keys are read back verbatim
      and reused across process restarts (module/process reloads included) so
      pseudonyms and encrypted traces stay stable.
    - Existing key files with unsafe permissions (not 0600), a parent that is not
      0700, wrong ownership, symlinks, non-regular files, or malformed/too-short
      contents raise `DeidentificationBlocked`; nothing is overwritten and no
      ephemeral fallback is returned.
    - If no key can be established (missing/unwritable key path, unusable secret
      directory), `DeidentificationBlocked` is raised.
    - New keys are created via an exclusive 0600 temp file and atomically linked
      into place (never overwriting a concurrently created key).

    Backup/rotation: rotating a key invalidates every stored pseudonym and every
    encrypted trace blob produced with the old key. Keep key-file backups
    consistent with the data they protect; rotation is an explicit operator
    action (replace the file contents + keep backups in sync), never automatic.
    The secret is never logged and never part of any outbound payload or trace
    record.
    """
    _ = required  # retained for compatibility; provisioning is always required/fail-closed.
    env = os.getenv(env_name)
    if env:
        return _validate_secret_bytes(env.encode("utf-8"), env_name)

    file_env = (os.getenv(file_env_name) or "").strip()
    if file_env:
        candidate_path = Path(file_env)
        _ensure_secret_parent(candidate_path)
    else:
        candidate_path = _default_secret_dir() / default_filename

    if candidate_path.is_symlink():
        raise DeidentificationBlocked(f"Secret file {candidate_path} must not be a symlink; refusing.")
    if candidate_path.exists():
        return _read_existing_secret(candidate_path)

    # No existing key: validate parent permissions, then generate exactly once.
    try:
        _check_secret_path_safety(candidate_path)
    except DeidentificationBlocked:
        raise
    except Exception as exc:
        raise DeidentificationBlocked(f"Cannot verify secret directory for {candidate_path}: {exc}") from exc

    key = secrets.token_bytes(length)
    return _create_secret_file_atomically(candidate_path, key)


def _pseudonym_key_source():
    return (
        os.getenv("DEID_PSEUDONYM_KEY") or "",
        os.getenv("DEID_PSEUDONYM_KEY_FILE") or "",
        os.getenv("DEID_SECRET_DIR") or "",
    )


def _get_key():
    global _PSEUDONYM_KEY, _PSEUDONYM_KEY_SOURCE
    source = _pseudonym_key_source()
    if _PSEUDONYM_KEY is not None and _PSEUDONYM_KEY_SOURCE == source:
        return _PSEUDONYM_KEY
    with _KEY_LOCK:
        source = _pseudonym_key_source()
        if _PSEUDONYM_KEY is not None and _PSEUDONYM_KEY_SOURCE == source:
            return _PSEUDONYM_KEY
        _PSEUDONYM_KEY = provision_local_secret(
            "DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE", "deid_pseudonym.key", length=32, required=True
        )
        _PSEUDONYM_KEY_SOURCE = source
        return _PSEUDONYM_KEY


def _provision_key_under_lock():
    """Re-provision the pseudonym key; caller MUST already hold `_KEY_LOCK`."""
    global _PSEUDONYM_KEY, _PSEUDONYM_KEY_SOURCE
    _PSEUDONYM_KEY = provision_local_secret(
        "DEID_PSEUDONYM_KEY", "DEID_PSEUDONYM_KEY_FILE", "deid_pseudonym.key", length=32, required=True
    )
    _PSEUDONYM_KEY_SOURCE = _pseudonym_key_source()
    return _PSEUDONYM_KEY


def reload_pseudonym_key():
    """Force re-provisioning of the pseudonym key (simulates a process/module reload).

    For tests only. Real processes keep the cached key for stability and never call
    this; persistence across restarts is provided by the on-disk key file.
    """
    global _PSEUDONYM_KEY, _PSEUDONYM_KEY_SOURCE
    with _KEY_LOCK:
        _PSEUDONYM_KEY = None
        _PSEUDONYM_KEY_SOURCE = None
        return _provision_key_under_lock()


class DeidentificationBlocked(Exception):
    """Raised when an outbound payload cannot be safely de-identified.

    The request MUST be blocked. Callers must not fall back to sending the
    original content.
    """


def _stable_index(category, value, scope):
    key = _get_key()
    msg = f"{scope or ''}|{category}|{value}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return int(digest[:10], 16) % 999 + 1


def _token(category, value, scope):
    return f"[{category}_{_stable_index(category, value, scope)}]"


# ---- Detectors --------------------------------------------------------------

_NAME_LABEL = (r"(?:имя|фио|фамилия|отчество|пациент\w*|врач\w*|доктор\w*|"
               r"родственник\w*|мама|папа|мать|отец|реб[её]нк\w*|кому|для|who|"
               r"patient(?:_?name)?\w*|doctor|physician|relative|mother|father|"
               r"child|full[\s_-]*name|name)")
_NAME_WORD = r"(?:[А-ЯЁA-Z]\.(?:[А-ЯЁA-Z]\.)?|[А-ЯЁA-Z][А-ЯЁA-Zа-яёa-z'’-]*)"
_NAME_CANDIDATE = rf"{_NAME_WORD}(?:[ \t]+{_NAME_WORD}){{0,3}}"
# NOTE: f-string brace escaping is required for regex quantifiers ({0,3}).
_NAME_ANCHOR_RE = re.compile(
    rf"(?<![A-Za-zА-Яа-яЁё0-9_])(?P<label>(?i:{_NAME_LABEL}))(?![A-Za-zА-Яа-яЁё0-9_])"
    rf"(?P<sep>[ \t]*(?:[\"'«»“”][ \t]*)?[:：=\-–—]?[ \t]*[\"'«»“”]?[ \t]*)"
    rf"(?P<name>{_NAME_CANDIDATE})"
)
_NAME_TOKEN_PATTERN = r"(?:[А-ЯЁA-Z][а-яёa-zА-ЯЁA-Z'’-]*|[А-ЯЁA-Z]\.(?:[ \t]?[А-ЯЁA-Z]\.?)?)"
_UNLABELED_NAME_RE = re.compile(
    rf"(?<![а-яёa-z]){_NAME_TOKEN_PATTERN}(?:[ \t]+{_NAME_TOKEN_PATTERN}){{1,2}}(?![а-яёa-z])"
)
_SINGLE_NAME_RE = re.compile(r"(?<![а-яёa-z])[А-ЯЁA-Z][а-яёa-z]+(?![а-яёa-z])")

# Strong name signals for conservative free-prose redaction. A single capitalized
# word is only treated as a name when it matches a known given name or a common
# surname ending (Russian/English), so clinical prose is not destroyed.
# NOTE: adjective endings (ий/ый/ая/яя/ой/ия) are intentionally NOT listed: they
# match ordinary clinical prose ("Аллергический", "Хронический", "Заключение").
_RUS_SURNAME_ENDINGS = (
    "ов", "ова", "ову", "овым", "ове", "ев", "ева", "еву", "евым", "еве",
    "ёв", "ёва", "ёву", "ёвым", "ёве", "овой", "евой",
    "ин", "ина", "ину", "иным", "ине", "ын", "ына", "ыну", "ыным", "ыне",
    "ко", "чук", "юк", "як", "швили", "дзе", "ян", "янц", "сон", "берг",
    "штейн", "штайн", "ман", "манн", "бург", "пол", "вич", "вна", "ична",
    "инична", "их", "ых",
)
# -ский/-ская adjectives are indistinguishable from clinical adjectives
# ("Хронический", "Аллергический", "Клинический", "Городскую"). Redact them
# only when the stem itself looks surname-derived (Ивановский -> Иванов+ский).
_RUS_SKY_ENDINGS = (
    "ский", "ская", "ского", "ской", "скому", "ским", "скую", "ские", "ских",
    "цкий", "цкая", "цкого", "цкой", "цкому", "цким", "цкую", "цкие", "цких",
)
_RUS_SKY_SURNAME_STEMS = ("ов", "ев", "ёв", "ин", "ын", "ян", "ан", "ун", "ец", "ич", "ко", "ук", "юк")
_ENG_SURNAME_ENDINGS = (
    "son", "berg", "stein", "sky", "ski", "ska", "ov", "ova", "ev", "eva",
    "in", "ina", "uk", "chuk", "ko", "ich", "vich", "yan", "ants", "wright",
    "cock", "field", "wood", "hill", "ton", "land", "more", "ford", "man", "mann",
)
_KNOWN_FIRST_NAMES = {
    # Russian given names / patronymics (nominative + common inflections), casefolded.
    "иван", "ивана", "ивану", "иваном", "иване", "иваныч",
    "пётр", "петра", "петру", "петром", "петре",
    "анна", "анны", "анне", "анну", "анной",
    "мария", "марии", "марию", "марией",
    "ольга", "ольги", "ольге", "ольгу", "ольгой",
    "сергей", "сергея", "сергею", "сергеем", "сергеевич", "сергеевна",
    "елена", "елены", "елене", "елену", "еленой",
    "дмитрий", "дмитрия", "дмитрию", "дмитрием", "дмитриевич", "дмитриевна",
    "алексей", "алексея", "алексею", "алексеем", "алексеевич", "алексеевна",
    "александр", "александра", "александру", "александром", "александрович", "александровна",
    "михаил", "михаила", "михаилу", "михаилом", "михайлович", "михайловна",
    "владимир", "владимира", "владимиру", "владимиром", "владимирович", "владимировна",
    "николай", "николая", "николаю", "николаем", "николаевич", "николаевна",
    "андрей", "андрея", "андрею", "андреем", "андреевич", "андреевна",
    "павел", "павла", "павлу", "павлом", "павлович", "павловна",
    "виктор", "виктора", "виктору", "виктором", "викторович", "викторовна",
    "игорь", "игоря", "игорю", "игорем", "игоревич", "игоревна",
    "олег", "олега", "олегу", "олегом", "олегович", "олеговна",
    "рома́н", "роман", "романа", "роману", "романом", "романович", "романовна",
    "кирилл", "кирилла", "кириллу", "кириллом",
    "максим", "максима", "максиму", "максимом",
    "артём", "артёма", "артёму", "артёмом", "артем", "артема", "артему", "артемом",
    "денис", "дениса", "денису", "денисом",
    "евгений", "евгения", "евгению", "евгением", "евгеньевич", "евгеньевна",
    "константин", "константина", "константину", "константином", "константинович", "константиновна",
    "борис", "бориса", "борису", "борисом", "борисович", "борисовна",
    "вадим", "вадима", "вадиму", "вадимом",
    "григорий", "григория", "григорию", "григорьевич", "григорьевна",
    "леонид", "леонида", "леониду", "леонидом", "леонидович", "леонидовна",
    "фёдор", "фёдора", "фёдору", "фёдором", "федор", "федора", "федору", "федором",
    "юрий", "юрия", "юрию", "юрием", "юрьевич", "юрьевна",
    "семён", "семёна", "семёну", "семёном", "семен", "семена", "семену", "семеном",
    "станислав", "станислава", "станиславу", "станиславом", "станиславович", "станиславовна",
    "вячеслав", "вячеслава", "вячеславу", "вячеславом", "вячеславович", "вячеславовна",
    "валерий", "валерия", "валерию", "валерием", "валерьевич", "валерьевна",
    "наталья", "натальи", "наталье", "наталью", "натальей",
    "наталия", "наталии", "наталию", "наталией",
    "татьяна", "татьяны", "татьяне", "татьяну", "татьяной",
    "екатерина", "екатерины", "екатерине", "екатерину", "екатериной",
    "ирина", "ирины", "ирине", "ирину", "ириной",
    "светлана", "светланы", "светлане", "светлану", "светланой",
    "галина", "галины", "галине", "галину", "галиной",
    "валентина", "валентины", "валентине", "валентину", "валентиной",
    "людмила", "людмилы", "людмиле", "людмилу", "людмилой",
    "надежда", "надежды", "надежде", "надежду", "надеждой",
    "любовь", "любови", "любовью",
    "вера", "веры", "вере", "веру", "верой",
    "анастасия", "анастасии", "анастасию", "анастасией",
    "юлия", "юлии", "юлию", "юлией",
    "дарья", "дарьи", "дарье", "дарью", "дарьей",
    "елизавета", "елизаветы", "елизавете", "елизавету", "елизаветой",
    "полина", "полины", "полине", "полину", "полиной",
    "ксения", "ксении", "ксению", "ксенией",
    "софья", "софьи", "софье", "софью", "софьей",
    "нина", "нины", "нине", "нину", "ниной",
    "зоя", "зои", "зое", "зою", "зоей",
    "раиса", "раисы", "раисе", "раису", "раисой",
    "лидия", "лидии", "лидию", "лидией",
    "оксана", "оксаны", "оксане", "оксану", "оксаной",
    "тамара", "тамары", "тамаре", "тамару", "тамарой",
    "марина", "марины", "марине", "марину", "мариной",
    "алла", "аллы", "алле", "аллу", "аллой",
    "виктория", "виктории", "викторию", "викторией",
    "петровна", "ивановна", "сергеевна",
    # English given names + common surnames.
    "john", "jane", "mary", "michael", "david", "anna", "peter", "alex", "alexander",
    "james", "robert", "patricia", "jennifer", "linda", "elizabeth", "richard",
    "thomas", "charles", "daniel", "matthew", "anthony", "mark", "donald", "steven",
    "paul", "andrew", "kenneth", "joshua", "kevin", "brian", "george", "edward",
    "ronald", "timothy", "jason", "jeffrey", "ryan", "jacob", "gary", "nicholas",
    "eric", "jonathan", "stephen", "larry", "justin", "scott", "brandon", "benjamin",
    "samuel", "gregory", "frank", "raymond", "patrick", "jack", "dennis", "jerry",
    "tyler", "aaron", "adam", "nathan", "henry", "douglas", "zachary", "kyle",
    "noah", "ethan", "jeremy", "christian", "keith", "roger", "terry", "gerald",
    "harold", "sean", "austin", "carl", "arthur", "lawrence", "dylan", "jesse",
    "jordan", "bruce", "albert", "gabriel", "logan", "alan", "wayne", "roy",
    "ralph", "randy", "eugene", "vincent", "russell", "elijah", "louis", "philip",
    "susan", "jessica", "sarah", "karen", "nancy", "lisa", "betty", "margaret",
    "sandra", "ashley", "kimberly", "emily", "donna", "michelle", "carol", "amanda",
    "melissa", "deborah", "stephanie", "rebecca", "laura", "helen", "sharon", "cynthia",
    "kathleen", "amy", "angela", "shirley", "brenda", "emma", "olivia", "sophia",
    "isabella", "mia", "charlotte", "amelia", "harper", "evelyn", "abigail", "ella",
    "smith", "johnson", "williams", "brown", "jones", "miller", "davis", "wilson",
    "anderson", "thomas", "taylor", "moore", "martin", "jackson", "thompson", "white",
    "harris", "clark", "lewis", "robinson", "walker", "young", "allen", "king",
    "wright", "scott", "torres", "nguyen", "hill", "flores", "green", "adams",
    "nelson", "baker", "hall", "rivera", "campbell", "mitchell", "carter", "roberts",
    "turner", "phillips", "parker", "evans", "edwards", "collins", "stewart", "morris",
    "murphy", "cook", "rogers", "morgan", "peterson", "cooper", "reed", "bailey",
    "bell", "gomez", "kelly", "howard", "ward", "cox", "diaz", "richardson", "wood",
    "watson", "brooks", "bennett", "gray", "james", "reyes", "cruz", "hughes",
    "price", "myers", "long", "foster", "sanders", "ross", "morales", "powell",
    "sullivan", "russell", "ortiz", "jenkins", "gutierrez", "perry", "butler",
    "barnes", "fisher", "henderson", "coleman", "simmons", "patterson", "jordan",
    "reynolds", "hamilton", "graham", "kim", "gonzalez", "alexander", "hamilton",
    # Additional common Russian given names (nominative + frequent forms).
    "алиса", "алисы", "алисе", "алису", "алисой",
    "алина", "алины", "алине", "алину", "алиной",
    "егор", "егора", "егору", "егором", "егорович", "егоровна",
    "глеб", "глеба", "глебу", "глебом",
    "илья", "ильи", "илье", "илью", "ильёй", "ильей",
    "никита", "никиты", "никите", "никиту", "никитой",
    "матвей", "матвея", "матвею", "матвеем",
    "арсений", "арсения", "арсению", "арсением", "арсеньевич", "арсеньевна",
    "тимур", "тимура", "тимуру", "тимуром",
    "руслан", "руслана", "руслану", "русланом", "русланович", "руслановна",
    "рустам", "рустама", "рустаму", "рустамом", "рустамович", "рустамовна",
    "давид", "давида", "давиду", "давидом",
    "мирон", "мирона", "мирону", "мироном",
    "савелий", "савелия", "савелию", "савелием",
    "тихон", "тихона", "тихону", "тихоном",
    "лука", "луки", "луке", "луку", "лукой",
    "вениамин", "вениамина", "вениамину", "вениамином",
    "василиса", "василисы", "василисе", "василису", "василисой",
    "диана", "дианы", "диане", "диану", "дианой",
    "карина", "карины", "карине", "карину", "кариной",
    "кристина", "кристины", "кристине", "кристину", "кристиной",
    "лилия", "лилии", "лилию", "лилией",
    "маргарита", "маргариты", "маргарите", "маргариту", "маргаритой",
    "милана", "миланы", "милане", "милану", "миланой",
    "нелли", "нелля", "нелле", "нелли",
    "регина", "регины", "регине", "регину", "региной",
    "роза", "розы", "розе", "розу", "розой",
    "сабина", "сабины", "сабине", "сабину", "сабиной",
    "стелла", "стеллы", "стелле", "стеллу", "стеллой",
    "эльвира", "эльвиры", "эльвире", "эльвиру", "эльвирой",
    "эмилия", "эмилии", "эмилию", "эмилией",
    "ясмина", "ясмины", "ясмине", "ясмину", "ясминой",
    "амина", "амины", "амине", "амину", "аминой",
    "лейла", "лейлы", "лейле", "лейлу", "лейлой",
    "мадина", "мадины", "мадине", "мадину", "мадиной",
    "фатима", "фатимы", "фатиме", "фатиму", "фатимой",
    "таисия", "таисии", "таисию", "таисией",
    "лев", "льва", "льву", "львом", "львович", "львовна",
    "фома", "фомы", "фоме", "фому", "фомой",
    "гордей", "гордея", "гордею", "гордеем",
    "демьян", "демьяна", "демьяну", "демьяном",
    "захар", "захара", "захару", "захаром",
    "игнат", "игната", "игнату", "игнатом",
    "кузьма", "кузьмы", "кузьме", "кузьму", "кузьмой",
    "назар", "назара", "назару", "назаром",
    "прохор", "прохора", "прохору", "прохором",
    "савва", "саввы", "савве", "савву", "саввой",
    "спартак", "спартака", "спартаку", "спартаком",
    "эдуард", "эдуарда", "эдуарду", "эдуардом", "эдуардович", "эдуардовна",
    "ростислав", "ростислава", "ростиславу", "ростиславом",
    "святослав", "святослава", "святославу", "святославом",
    "влад", "влада", "владу", "владом", "влада", "влады", "владе", "владу", "владой",
    "владлена", "владлены", "владлене", "владлену", "владленой",
    "снежана", "снежаны", "снежане", "снежану", "снежаной",
    "алия", "алии", "алию", "алией",
}


def _looks_like_name(word):
    """Conservative strong-signal check for a personal name in free prose.

    Returns True only for tokens that look like a given name or a surname (Russian
    or English, including common inflections). Unknown capitalized words are NOT
    treated as names, so clinical and structural prose is preserved.
    """
    if not word or len(word) < 3 or len(word) > 24:
        return False
    low = word.casefold()
    if low in _MEDICAL_DENY or low in _PROSE_DENY:
        return False
    if low in _KNOWN_FIRST_NAMES:
        return True
    if any(low.endswith(end) and len(low) > len(end) + 2 and not low.endswith("инг")
           for end in _RUS_SURNAME_ENDINGS):
        return True
    for end in _RUS_SKY_ENDINGS:
        if low.endswith(end):
            stem = low[:-len(end)]
            if len(stem) >= 4 and stem.endswith(_RUS_SKY_SURNAME_STEMS):
                return True
    if any(low.endswith(end) and len(low) > len(end) + 2 for end in _ENG_SURNAME_ENDINGS):
        return True
    return False


_INITIALS_RE = re.compile(r"^[А-ЯЁA-Z]\.(?:\s?[А-ЯЁA-Z]\.?)?$")
_STRONG_NAME_LABELS = {
    "имя", "фио", "фамилия", "отчество", "пациент", "пациентка", "пациентки",
    "пациентке", "пациентку", "пациенткой", "врач", "доктор", "родственник",
    "мать", "отец", "ребёнок", "ребенок", "child", "patient", "patient_name",
    "doctor", "physician", "relative", "mother", "father", "full name",
    "full_name", "full-name", "name",
}


def _label_anchor_is_name(label, candidate, sep=""):
    """Decide whether a label-anchored candidate is plausibly a personal name.

    Preserves prose after weak labels ("для Острого...") and clinical words after
    accidental label collisions, and does not redact a sentence-initial verb/noun
    after a person label when the separator is only whitespace (for example
    "Пациент жалуется на кашель" must stay intact). Accepts known names,
    surname-like tokens, initials, or explicitly delimited identity fields
    ("Пациент: Хаус", JSON `"doctor":"Хаус"`).
    """
    tokens = [t for t in candidate.split() if t]
    if not tokens:
        return False
    for token in tokens:
        low = token.casefold().strip(".")
        if low in _MEDICAL_DENY or low in _PROSE_DENY:
            return False
    if any(_INITIALS_RE.match(t) for t in tokens):
        return True
    if any(_looks_like_name(t.strip(".")) for t in tokens):
        return True
    normalized_label = label.casefold().strip()
    explicit_separator = bool(re.search(r"[:：=\-–—\"'«»“”]", sep or ""))
    if normalized_label in _STRONG_NAME_LABELS and explicit_separator:
        # Explicitly labelled identity field: accept rare/unknown names too.
        return True
    if len(tokens) >= 2 and all(_looks_like_name(t.strip(".")) for t in tokens):
        return True
    return False


_PHONE_RE = re.compile(
    r"(?i)(?:\+\d[\d\s().-]{6,}\d|\b\d{3}[\s)(-]+\d{3}[\s-]+\d{2}[\s-]+\d{2}\b|"
    r"tel(?:ephone)?\s*[:：]?\s*\S{6,})"
)

_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.|qr:|mailto:)\S*[^\s.,;:)\]}'\"]?")

# Unix paths must not start inside a slash date ("01/02/2010"): require a
# non-word character before the leading slash.
_PATH_RE = re.compile(r"(?i)(?:[A-Z]:\\[^,\n]{1,80}|(?<![\wА-Яа-яЁё])/[^/\s]{1,40}(?:/[^/\s]{1,40})+)")

_FILENAME_TOKEN_RE = re.compile(r"\b[\wА-ЯЁа-яё.-]+\.(?:pdf|png|jpe?g|webp|tiff?|bmp|txt)\b", re.I)

_ADDRESS_PREFIX = (r"(?:\бул\.?\b|\bулиц\w*\b|\bпросп\w*\b|\bпер\.?\b|\bпереул\w*\b|\bбул\.?\b|\bбульвар\w*\b|"
                   r"\bд\.?\s*\d+[а-яё]?\b|\bкв\.?\s*\d+\b|\bиндекс\w*\b|\bstreet\b|\bst\b|\bave\b|\bavenue\b|"
                   r"\bblvd\b|\bboulevard\b|\bapt\b|\bapartment\b|\bpo\s*box\b|\bpostal\b|\baddress\b|\bhouse\s+number\b)")
_ADDRESS_KEYWORD_RUN_RE = re.compile(
    r"(?i)\b\d{1,4}[А-ЯЁA-Zа-яёa-z]?\s+[А-ЯЁA-Z][а-яёa-z]+\s+(?:ул|улиц|просп|пер|переул|бул|бульвар|"
    r"street|st|ave|avenue|blvd|boulevard|apt|apartment)\w*\b"
)
_ADDRESS_RE = re.compile(
    rf"(?i){_ADDRESS_PREFIX}\s*[,:：]?\s*[А-ЯЁA-Z][А-ЯЁA-Zа-яёa-z0-9]{{0,19}}(?:\s+[0-9А-ЯЁA-Zа-яёa-z]{{1,20}})?"
)

_DOB_RE = re.compile(
    r"(?i)(?:дата\s+рождени\w*|родил\w*\s+(?:с\w*\s+)?(?:в\s+)?|"
    r"г\.?\s*р\.?|д\.?\s*р\.?|"
    r"dob|birth\s+date|born)\s*[:：]?\s*"
    r"(\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}[./-]\d{1,2}[./-]\d{1,2})"
)

_DOB_POSTFIX_RE = re.compile(
    r"(?i)(?P<date>\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b\d{4}[./-]\d{1,2}[./-]\d{1,2}\b)"
    r"\s*(?:г\.?\s*р\.?|года?\s+рождения|year\s+of\s+birth)\b"
)
_DATE_RE = re.compile(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b\d{4}[./-]\d{1,2}[./-]\d{1,2}\b")

_FACILITY_PREFIX = (r"(?:ГБУЗ|ФГБУ|НИИ|Городск\w*\s+(?:клиник\w*|больниц\w*)|"
                    r"(?:клиник\w*|больниц\w*|медицинск\w*\s+центр\w*|медцентр|"
                    r"health\s+center|medical\s+center|clinic|hospital))")
_FACILITY_RE = re.compile(rf"(?i)\b{_FACILITY_PREFIX}\s+[А-ЯЁA-Z][А-ЯЁA-Zа-яёa-z]{{1,20}}")

_ID_RE = re.compile(
    r"(?i)(?:паспорт|passport|серия\s+документ\w*|медицинск\w*\s*(?:карт\w*|номер|полис)|"
    r"полис|policy|номер\s*(?:карты|документ\w*|полис\w*)|account|id|медкарт\w*)\s*[:：]?\s*"
    r"([A-ZА-ЯЁ0-9][A-ZА-ЯЁ0-9\s-]{5,})"
)
_BARE_ID_RE = re.compile(r"\b\d{9,}\b")


def _shift_date(value, scope):
    """Consistently shift a parsed date by a per-scope secret offset (days).

    Preserves intervals and order because the offset is constant for a scope.
    Unparseable values become generalized [DATE_n] tokens.

    NOTE: shifting is intentionally NOT idempotent. Exactly-once sanitization is
    enforced structurally at the single transport boundary, not by making dates
    shift-stable (which would require storing originals or watermarking payloads).
    """
    raw = value
    try:
        if "-" in raw and raw.count("-") >= 2:
            y, m, d = map(int, raw.split("-"))
            style = "iso"
        elif "." in raw:
            d, m, y = map(int, raw.split("."))
            style = "dot"
        elif "/" in raw:
            parts = raw.split("/")
            if len(parts) == 3:
                d, m, y = map(int, parts)
                style = "slash"
            else:
                raise ValueError
        else:
            raise ValueError
        base = date(y, m, d)
    except Exception:
        return _token(CAT_DATE, raw, scope)
    offset = _stable_index("DATE_SHIFT", "offset", scope)
    shifted = base + timedelta(days=offset % 3650 - 1825)
    if style == "iso":
        return shifted.isoformat()
    if style == "dot":
        return f"{shifted.day:02d}.{shifted.month:02d}.{shifted.year:04d}"
    return f"{shifted.day:02d}/{shifted.month:02d}/{shifted.year:04d}"


def _looks_medical(token_text):
    low = token_text.casefold()
    tokens = re.findall(r"[0-9a-zа-яё]+(?:[-/][0-9a-zа-яё]+)*", low)
    if any(token in _MEDICAL_DENY or token in _PROSE_DENY for token in tokens):
        return True
    # Phrase-level terms containing spaces (if any) still match as substrings,
    # but single-token vocabulary is matched by whole token to avoid false hits
    # like "нова" inside "Иванова".
    return any(
        term in low for term in _MEDICAL_DENY
        if (" " in term or "/" in term or len(term) >= 10)
        and term not in {"гемоглобин", "ферритин", "билирубин", "креатинин", "холестерин"}
    )


def _looks_dosage_around(text, match_end):
    return bool(_DOSAGE_RE.search(text, max(0, match_end - 12), match_end + 12))


def _clinical_or_prose(token):
    low = token.casefold()
    return low in _MEDICAL_DENY or low in _PROSE_DENY


def redact_text(text, scope="archive"):
    """Redact a single text span (used for trace payloads). Counts discarded."""
    return _redact_text(text, scope, {})


def _redact_text(text, scope, categories):
    if not isinstance(text, str):
        raise DeidentificationBlocked("Outbound payload contains non-string content; raw attachments are prohibited.")
    if "\x00" in text:
        raise DeidentificationBlocked("Outbound payload contains NUL bytes; binary content is prohibited.")
    if len(text) > MAX_CONTENT_CHARS:
        raise DeidentificationBlocked("Outbound payload too large; refusing to send unverified content.")
    nonprint = sum(1 for c in text if ord(c) < 32 and c not in "\n\r\t")
    if text and nonprint / max(1, len(text)) > MAX_NONPRINTABLE_RATIO:
        raise DeidentificationBlocked("Outbound payload looks binary; raw attachments are prohibited.")

    def _count(cat, n=1):
        categories[cat] = categories.get(cat, 0) + n

    # URLs first so path/filename detectors cannot partially consume URL tails.
    text, n = _URL_RE.subn(lambda m: _token(CAT_URL, m.group(0), scope), text)
    if n:
        _count(CAT_URL, n)
    text, n = _EMAIL_RE.subn(lambda m: _token(CAT_EMAIL, m.group(0), scope), text)
    if n:
        _count(CAT_EMAIL, n)

    def _dob_repl(m):
        val = m.group(1) or m.group(0)
        _count(CAT_DOB)
        return _token(CAT_DOB, val, scope)
    text, n = _DOB_RE.subn(_dob_repl, text)

    def _dob_postfix_repl(m):
        _count(CAT_DOB)
        return _token(CAT_DOB, m.group("date"), scope)
    text, n = _DOB_POSTFIX_RE.subn(_dob_postfix_repl, text)

    date_hits = [m for m in _DATE_RE.finditer(text)]
    if date_hits:
        _count(CAT_DATE, len(date_hits))
        for m in reversed(date_hits):
            if m.group(0).startswith("["):
                continue
            repl = _shift_date(m.group(0), scope)
            text = text[:m.start()] + repl + text[m.end():]

    # Paths/filenames after dates so slash dates are shifted, not eaten as paths.
    text, n = _PATH_RE.subn(lambda m: _token(CAT_ID, "path", scope), text)
    if n:
        _count(CAT_ID, n)
    text, n = _FILENAME_TOKEN_RE.subn(lambda m: _token(CAT_ID, "filename", scope), text)
    if n:
        _count(CAT_ID, n)
    text, n = _ADDRESS_KEYWORD_RUN_RE.subn(lambda m: _token(CAT_ADDRESS, m.group(0), scope), text)
    if n:
        _count(CAT_ADDRESS, n)

    # Phones must not eat already-shifted dates; skip date-shaped matches.
    def _phone_repl(m):
        span = m.group(0)
        if _DATE_RE.search(span):
            return span
        _count(CAT_PHONE)
        return _token(CAT_PHONE, span, scope)
    text, n = _PHONE_RE.subn(_phone_repl, text)
    if n:
        _count(CAT_PHONE, n)

    def _address_repl(m):
        span = m.group(0)
        first_word = span.split()[0] if span.split() else span
        if _clinical_or_prose(first_word) or _looks_medical(span) or _looks_dosage_around(text, m.end()):
            return span
        _count(CAT_ADDRESS)
        return _token(CAT_ADDRESS, span, scope)
    text, n = _ADDRESS_RE.subn(_address_repl, text)
    if n:
        _count(CAT_ADDRESS, n)

    def _facility_repl(m):
        span = m.group(0)
        first = span.split()[0] if span.split() else span
        if _clinical_or_prose(first) or _looks_medical(span):
            return span
        _count(CAT_FACILITY)
        return _token(CAT_FACILITY, span, scope)
    text, n = _FACILITY_RE.subn(_facility_repl, text)
    if n:
        _count(CAT_FACILITY, n)

    def _id_repl(m):
        val = m.group(1) or m.group(0)
        _count(CAT_ID)
        return _token(CAT_ID, val, scope)
    text, n = _ID_RE.subn(_id_repl, text)
    text, n = _BARE_ID_RE.subn(lambda m: _token(CAT_ID, m.group(0), scope), text)
    if n:
        _count(CAT_ID, n)

    # Names: label-anchored first. Keep the label/separator intact; only the
    # name itself becomes a pseudonym so clinical/context prose is preserved.
    def _anchor_repl(m):
        label = m.group("label") or ""
        candidate = m.group("name") or ""
        if not _label_anchor_is_name(label, candidate, m.group("sep") or ""):
            return m.group(0)
        _count(CAT_PATIENT)
        return label + (m.group("sep") or "") + _token(CAT_PATIENT, candidate, scope)
    text, n = _NAME_ANCHOR_RE.subn(_anchor_repl, text)
    if n:
        _count(CAT_PATIENT, n)

    def _name_repl(m):
        word = m.group(0)
        tokens = word.split()
        if any(t.casefold().strip(".") in _PROSE_DENY for t in tokens):
            return word
        if _looks_medical(word):
            return word
        # Multi-token capitalized runs (Иван Иванов, John Smith, Иванов И.И.)
        # are strong name signals when at least one token is name-like or an
        # initial; unknown structural lead-ins are preserved. Dosage proximity
        # must NOT suppress a strong name signal.
        if not any(_looks_like_name(t.strip(".")) or _INITIALS_RE.match(t) for t in tokens):
            return word
        _count(CAT_PATIENT)
        return _token(CAT_PATIENT, word, scope)
    text, n = _UNLABELED_NAME_RE.subn(_name_repl, text)
    if n:
        _count(CAT_PATIENT, n)

    def _single_name_repl(m):
        word = m.group(0)
        low = word.casefold()
        if low in _PROSE_DENY or low in _MEDICAL_DENY:
            return word
        if _looks_medical(word):
            return word
        # Strong name signals (known given names, Russian/English surname
        # endings including common inflections: Иванов/Иванова/Иванову/Ивановым)
        # are always redacted, even unlabeled in free prose and even next to a
        # dosage. Unknown capitalized prose words without a name signal survive
        # (documented residual false-negative limitation).
        if not _looks_like_name(word):
            return word
        _count(CAT_PATIENT)
        return _token(CAT_PATIENT, word, scope)
    text, n = _SINGLE_NAME_RE.subn(_single_name_repl, text)
    if n:
        _count(CAT_PATIENT, n)

    return text


def prepare_outbound(messages, scope=None):
    """Sanitize every outbound message through the de-identification boundary.

    Returns (sanitized_messages, redaction_summary). Raises DeidentificationBlocked when the
    payload cannot be safely de-identified; in that case the caller MUST NOT
    send anything.

    `messages` may be a list of {"role","content"} dicts (content must be str),
    or a plain string (treated as a single user message).

    Exactly-once contract (Stage 0.1): this is the ONLY redaction pass and it is
    owned by the transport boundary `ai_provider.chat_completion()`. Callers pass
    RAW local messages to `chat_completion()`; pre-sanitizing before handing the
    payload to `chat_completion()` double-shifts dates (shifting is deliberately
    not idempotent) and double-pseudonymizes. There is no bypass marker anywhere:
    the single pass is enforced structurally by the call graph plus the
    test-visible `outbound_counter()` (one increment per real outbound request).
    """
    global _OUTBOUND_INVOCATIONS
    scope_fp = hashlib.sha256(str(scope or "").encode("utf-8")).hexdigest()[:12] if scope else ""
    summary = {"blocked": False, "scope_fp": scope_fp, "categories": {}}
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if not isinstance(messages, list):
        raise DeidentificationBlocked("Outbound payload is not a message list; refusing to send.")
    sanitized = []
    for msg in messages:
        if not isinstance(msg, dict) or "content" not in msg:
            raise DeidentificationBlocked("Outbound message has no content; refusing to send.")
        content = msg.get("content")
        if isinstance(content, list):
            raise DeidentificationBlocked("Multimodal outbound content is prohibited; send sanitized text only.")
        if not isinstance(content, str):
            raise DeidentificationBlocked("Outbound content is not text; raw attachments are prohibited.")
        role = msg.get("role", "user")
        if not isinstance(role, str) or role not in {"system", "user", "assistant", "developer", "tool"}:
            role = "user"
        redacted = _redact_text(content, scope, summary["categories"])
        sanitized.append({"role": role, "content": redacted})
    summary["total"] = sum(summary["categories"].values())
    _OUTBOUND_INVOCATIONS += 1
    return sanitized, summary


def enforce_for(chat_completion_fn, messages, *args, scope=None, **kwargs):
    """Deprecated compatibility shim: forward raw messages to the transport boundary.

    `ai_provider.chat_completion()` is the ONLY place that calls
    `prepare_outbound()`. This shim deliberately does NOT sanitize, so wrapping
    the transport cannot double-shift dates.
    """
    return chat_completion_fn(messages, *args, **kwargs)


def _selftest():
    scope = "family_test"
    text = ("Пациент: Иванов Иван Иванович, дата рождения 12.03.2010, тел +7 (900) 123-45-67, "
            "email ivanov@example.com, ул. Ленина 15, кв. 7, г. Москва. "
            "Гемоглобин 120 г/л, диагноз: анемия. Паспорт 1234 567890. "
            "https://example.com/report.pdf")
    out, summary = prepare_outbound([{"role": "user", "content": text}], scope=scope)
    joined = out[0]["content"]
    assert "Иванов" not in joined and "+7" not in joined and "ivanov@example.com" not in joined
    assert "12.03.2010" not in joined
    assert "анемия" in joined and "Гемоглобин 120 г/л" in joined
    assert summary["total"] > 0
    out2, _ = prepare_outbound([{"role": "user", "content": text}], scope=scope)
    assert out2[0]["content"] == joined
    t3, _ = prepare_outbound([{"role": "user", "content": "Пациент: Петров Пётр"}], scope=scope)
    assert "[PATIENT_" in t3[0]["content"]
    # Free-prose single-word inflected surnames must be redacted (Stage 0.1), even
    # next to a dosage; clinical values are preserved.
    fp, _ = prepare_outbound([{"role": "user", "content": "Иванов пришёл на приём."}], scope=scope)
    assert "[PATIENT_" in fp[0]["content"] and "Иванов" not in fp[0]["content"], fp[0]["content"]
    inflected_cases = [
        ("Иванов пришёл на приём.", True, False),
        ("Иванова пришла на приём.", True, False),
        ("Иванову назначили приём.", True, False),
        ("У пациента Иванова 120 г/л.", True, True),
        ("Петрову выдали 500 мг парацетамола.", True, True),
    ]
    for inflected_text, expect_redaction, has_value in inflected_cases:
        inf, _ = prepare_outbound([{"role": "user", "content": inflected_text}], scope=scope)
        if expect_redaction:
            assert "[PATIENT_" in inf[0]["content"], inflected_text
            for raw_name in ("Иванов", "Иванова", "Иванову", "Петров", "Петрову"):
                assert raw_name not in inf[0]["content"], (inflected_text, inf[0]["content"])
        if has_value:
            assert "120 г/л" in inf[0]["content"] or "500 мг" in inf[0]["content"], inf[0]["content"]
    # Clinical prose must survive.
    cl, _ = prepare_outbound([{"role": "user", "content": "Гемоглобин 120 г/л, температура 38.5, анемия."}], scope=scope)
    assert "Гемоглобин 120 г/л" in cl[0]["content"] and "анемия" in cl[0]["content"] and "температура" in cl[0]["content"], cl[0]["content"]
    # Unknown capitalized prose words without a name signal survive (documented
    # residual false-negative limitation of conservative detection).
    uk, _ = prepare_outbound([{"role": "user", "content": "Общий анализ крови, приём утром."}], scope=scope)
    assert "Общий" in uk[0]["content"]
    # Fail closed on unsafe payloads.
    try:
        prepare_outbound([{"role": "user", "content": b"bytes"}])
        raise AssertionError("binary content must be blocked")
    except DeidentificationBlocked:
        pass
    try:
        prepare_outbound([{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}])
        raise AssertionError("multimodal content must be blocked")
    except DeidentificationBlocked:
        pass
    # Exactly-once: one counter increment per real sanitization pass.
    reset_outbound_counter()
    prepare_outbound([{"role": "user", "content": "Пациент: Иванов scope-count"}], scope=scope)
    assert outbound_counter() == 1, "prepare_outbound must count exactly one invocation per pass"
    # Key path safety: an existing key with unsafe permissions must fail closed.
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as _td:
        _bad_dir = _P(_td) / "secrets"
        _bad_dir.mkdir()
        _bad_dir.chmod(0o755)
        _bad_key = _bad_dir / "deid_pseudonym.key"
        _bad_key.write_bytes(b"x" * 32)
        _bad_key.chmod(0o644)
        import os as _os
        _old_env = dict(_os.environ)
        try:
            _os.environ["DEID_SECRET_DIR"] = str(_bad_dir)
            _os.environ.pop("DEID_PSEUDONYM_KEY", None)
            _os.environ.pop("DEID_PSEUDONYM_KEY_FILE", None)
            reload_pseudonym_key()
            _get_key()
            raise AssertionError("unsafe key permissions must fail closed")
        except DeidentificationBlocked:
            pass
        finally:
            _os.environ.clear()
            _os.environ.update(_old_env)
            reload_pseudonym_key()
    # Missing/unwritable key path must fail closed (no ephemeral fallback).
    with tempfile.TemporaryDirectory() as _td:
        _file_as_dir = _P(_td) / "not_a_directory"
        _file_as_dir.write_text("not a directory")
        _os.environ["DEID_SECRET_DIR"] = str(_file_as_dir)
        _os.environ.pop("DEID_PSEUDONYM_KEY", None)
        _os.environ.pop("DEID_PSEUDONYM_KEY_FILE", None)
        try:
            reload_pseudonym_key()
            _get_key()
            raise AssertionError("unwritable key path must fail closed")
        except DeidentificationBlocked:
            pass
        finally:
            _os.environ.clear()
            _os.environ.update(_old_env)
            reload_pseudonym_key()
    # Key persistence across simulated reload.
    k1 = _get_key()
    k2 = reload_pseudonym_key()
    assert k1 == k2, "pseudonym key must be stable across simulated reloads"
    return True
if __name__ == "__main__":
    print("deid selftest:", _selftest())