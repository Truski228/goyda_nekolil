from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import json, re, random, math


MOODS = {'playful','warm','teasing','tired','focused','pensive','mildly_sulky','calm','excited'}
REACTIONS = {'❤️','👍','🔥','🥰','👏','😁','🤔','😱','🤯','😢','🎉','🤩','🤝','👀','😎','🤣','💯','🫡','💔','😭','🗿','😴','🤨','🤪','😘','🤗','🤭','🙈','😇','💅','😈','🆒','🦄','🤷','🤷‍♂','💋','⚡','🌚','🙊','💘','🍓','🍾','🐳','🤓'}
MEDIA = {'none','photo','gif','sticker','voice','video'}


def now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def local_dt(ts: float, tz: str) -> datetime:
    return datetime.fromtimestamp(ts,ZoneInfo(tz))


def local_day(ts: float, tz: str) -> str:
    return local_dt(ts,tz).date().isoformat()


def in_quiet(hour: int, start: int, end: int) -> bool:
    if start == end: return False
    return start <= hour < end if start < end else hour >= start or hour < end


def clipped(value, limit: int = 500) -> str:
    return value.strip()[:limit] if isinstance(value,str) else ''


def object_json(raw: str) -> dict:
    """Extract exactly the first parseable JSON object; tolerate code fences."""
    if not isinstance(raw,str): return {}
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{',raw[:50000]):
        try:
            value,_ = decoder.raw_decode(raw[match.start():])
            if isinstance(value,dict): return value
        except (ValueError,TypeError): pass
    return {}


def text_list(value, limit=5, max_chars=1800) -> list[str]:
    if isinstance(value,str): value=[value]
    if not isinstance(value,list): return []
    return [clipped(x,max_chars) for x in value[:limit] if clipped(x,max_chars)]


@dataclass
class State:
    mood: str = 'playful'
    energy: int = 80
    activity: str = 'свободная минутка между делами'
    event: str = ''
    updated: float = 0.0
    slot: str = ''
    last_initiative: str = ''

    @classmethod
    def load(cls, raw: str) -> 'State':
        d = object_json(raw)
        s = cls()
        s.mood = d.get('mood','playful') if isinstance(d.get('mood'),str) and d.get('mood') in MOODS else 'playful'
        try: s.energy = max(0,min(100,int(d.get('energy',80))))
        except (ValueError,TypeError): pass
        s.activity = clipped(d.get('activity'),200) or s.activity
        s.event = clipped(d.get('event'),300)
        try: s.updated = float(d.get('updated',0))
        except (ValueError,TypeError): pass
        s.slot = clipped(d.get('slot'),80)
        s.last_initiative = clipped(d.get('last_initiative'),200)
        return s

    def dump(self): return json.dumps(asdict(self),ensure_ascii=False)


ACTIVITIES = {
    'night': ['отдыхает','поздно вернулся домой','пытается выспаться'],
    'morning': ['ищет что-нибудь сладкое к завтраку','собирается на занятия','в дороге в техникум'],
    'day': ['занят со студентами','заглянул в кафе между делами','заканчивает бумажную работу','возвращается с вымышленного задания'],
    'evening': ['гуляет по Токио','покупает десерт','отдыхает после работы','болтает с коллегами']}


def advance_life(state: State, ts: float, tz: str, rng=random) -> State:
    dt=local_dt(ts,tz); hour=dt.hour
    period='night' if hour<6 else 'morning' if hour<11 else 'day' if hour<18 else 'evening'
    slot=f'{dt.date()}:{period}'
    if state.slot != slot:
        state.slot=slot
        state.activity=rng.choice(ACTIVITIES[period])
        state.energy={'night':28,'morning':78,'day':72,'evening':52}[period]
        state.event=''
        state.mood=rng.choice(['playful','warm','calm','teasing'] if period!='night' else ['tired','calm'])
    elif state.updated and ts-state.updated>7200 and state.mood=='mildly_sulky':
        state.mood='calm'
    state.updated=ts
    return state


@dataclass
class Plan:
    mood: str = 'playful'
    direction: str = ''
    event: str = ''
    media: str = 'none'
    media_query: str = ''
    media_id: int | None = None
    explicit_media: bool = False
    reaction: str = ''
    facts: list = None
    initiative: bool = True

    @classmethod
    def parse(cls, raw: str, fallback_mood: str='playful') -> 'Plan':
        d=object_json(raw); p=cls(mood=fallback_mood, facts=[])
        if isinstance(d.get('mood'),str) and d.get('mood') in MOODS: p.mood=d['mood']
        p.direction=clipped(d.get('direction'),500)
        p.event=clipped(d.get('event'),220)
        p.media=d.get('media') if isinstance(d.get('media'),str) and d.get('media') in MEDIA else 'none'
        p.media_query=clipped(d.get('media_query'),800)
        if type(d.get('media_id')) is int and d['media_id']>0: p.media_id=d['media_id']
        p.explicit_media=d.get('explicit_media') is True
        p.reaction=d.get('reaction') if isinstance(d.get('reaction'),str) and d.get('reaction') in REACTIONS else ''
        p.initiative=d.get('initiative') is not False
        for f in d.get('facts',[])[:6] if isinstance(d.get('facts'),list) else []:
            if isinstance(f,dict):
                key=clipped(f.get('key'),80).lower(); value=clipped(f.get('value'),500)
                if key and value and f.get('confirmed') is True: p.facts.append((key,value))
        return p


@dataclass
class Reply:
    messages: list[str]
    caption: str = ''

    @classmethod
    def parse(cls, raw: str) -> 'Reply':
        d=object_json(raw)
        messages=text_list(d.get('messages'),5,1800)
        if messages: return cls(messages,clipped(d.get('caption'),700))
        # Providers that ignore the JSON instruction sometimes return useful plain text.
        candidate=clipped(raw,3500)
        if d or candidate.startswith(('{','```','[','<think>')): return cls([])
        return cls([candidate] if candidate else [])


def terms(text: str) -> set[str]:
    return {w[:6] for w in re.findall(r'[^\W\d_]+',text.casefold(),flags=re.UNICODE) if len(w)>=3}


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a)!=len(b): return 0.0
    try:
        dot=sum(x*y for x,y in zip(a,b)); norm=math.sqrt(sum(x*x for x in a)*sum(y*y for y in b))
        return max(-1,min(1,dot/norm)) if norm and math.isfinite(dot) and math.isfinite(norm) else 0.0
    except (TypeError,ValueError,OverflowError): return 0.0
