from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo
import os
from urllib.parse import urlsplit


def env(name: str, default: str = '') -> str:
    return os.getenv(name, default).strip()


def integer(name: str, default: int, lo: int, hi: int) -> int:
    value = int(env(name, str(default)))
    if not lo <= value <= hi:
        raise ValueError(f'{name} must be between {lo} and {hi}')
    return value


def flag(name: str, default: bool = False) -> bool:
    return env(name, 'true' if default else 'false').lower() in {'1','yes','true','on'}


REASONING_LEVELS = {'','none','minimal','low','medium','high','xhigh','max'}


def reasoning_level(name: str) -> str:
    value=env(name).lower()
    if value not in REASONING_LEVELS:
        raise ValueError(f'{name}: use none, minimal, low, medium, high, xhigh, max or blank')
    return value


def base_url(value: str) -> str:
    value = value.rstrip('/')
    if value:
        p = urlsplit(value)
        if p.scheme not in {'http','https'} or not p.netloc or p.username or p.password or p.query or p.fragment:
            raise ValueError('API base URL must be an HTTP(S) base URL without credentials or query')
    return value


@dataclass(frozen=True)
class Endpoint:
    base: str = ''
    key: str = field(default='', repr=False)
    model: str = ''

    @property
    def enabled(self) -> bool:
        return bool(self.base and self.model)


def endpoint(prefix: str, common: Endpoint, fallback_model: str = '') -> Endpoint:
    model = env(f'{prefix}_MODEL', fallback_model)
    explicit_base = env(f'{prefix}_BASE_URL')
    key = env(f'{prefix}_API_KEY')
    # Do not forward a shared key to a different host unless explicitly configured.
    return Endpoint(base_url(explicit_base or common.base),
                    key or (common.key if not explicit_base or base_url(explicit_base) == common.base else ''), model)


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    admin_ids: frozenset[int]
    db_path: Path
    timezone: str
    character_timezone: str
    name: str
    relationship: str
    main: Endpoint
    cheap: Endpoint
    vision: Endpoint
    embedding: Endpoint
    image: Endpoint
    speech: Endpoint
    stt: Endpoint
    giphy_key: str = field(repr=False)
    video_url: str
    video_key: str = field(repr=False)
    image_size: str
    speech_voice: str
    auto_media: bool
    proactive: bool
    quiet_start: int
    quiet_end: int
    proactive_min_minutes: int
    proactive_max_minutes: int
    proactive_daily: int
    main_daily: int
    cheap_daily: int
    media_daily: int
    speech_daily: int
    embedding_daily: int
    history_limit: int
    summary_every: int
    model_timeout: int
    debounce_seconds: int
    typing_delay: bool
    max_input_chars: int
    media_catalog: Path
    main_reasoning: str = ''
    cheap_reasoning: str = ''
    vision_reasoning: str = ''
    main_max_tokens: int = 0
    cheap_max_tokens: int = 0
    vision_max_tokens: int = 0
    learn_media: bool = True
    reuse_media: bool = True
    media_reuse_cooldown: int = 180
    learned_media_limit: int = 500
    media_reuse_daily: int = 25
    gif_search_daily: int = 12
    auto_discover_gifs: bool = True

    @classmethod
    def from_env(cls) -> 'Settings':
        ids = frozenset(int(x.strip()) for x in env('ALLOWED_TELEGRAM_IDS').split(',') if x.strip())
        if any(x <= 0 for x in ids):
            raise ValueError('ALLOWED_TELEGRAM_IDS accepts positive Telegram user IDs only')
        token = env('BOT_TOKEN') or env('TELEGRAM_BOT_TOKEN') or env('API_TOKEN')
        if not token:
            raise ValueError('BOT_TOKEN is required')
        common = Endpoint(base_url(env('AI_BASE_URL') or env('OPENAI_BASE_URL')), env('AI_API_KEY') or env('OPENAI_API_KEY'))
        main = endpoint('MAIN', common)
        cheap = endpoint('CHEAP', common)
        if not main.enabled or not cheap.enabled:
            raise ValueError('Set AI_BASE_URL (or separate MAIN/CHEAP_BASE_URL), MAIN_MODEL and CHEAP_MODEL')
        # Vision is intentionally opt-in; access to a cheap text model does not imply vision support.
        vision = endpoint('VISION', cheap)
        tz = env('USER_TIMEZONE','Asia/Bangkok'); ctz = env('CHARACTER_TIMEZONE','Asia/Tokyo')
        ZoneInfo(tz); ZoneInfo(ctz)
        data = Path(env('DATA_DIR', '/app/data' if Path('/app').exists() else './data'))
        pmin = integer('PROACTIVE_MIN_MINUTES',120,15,1440)
        pmax = integer('PROACTIVE_MAX_MINUTES',300,pmin,2880)
        return cls(token, ids, Path(env('DATABASE_PATH',str(data/'satoru.sqlite3'))), tz, ctz,
                   env('USER_DISPLAY_NAME',''), env('RELATIONSHIP_CONTEXT','Вы давно знакомы и тепло общаетесь; отношения развиваются естественно.')[:1500],
                   main,cheap,vision,endpoint('EMBEDDING',common),endpoint('IMAGE',common),endpoint('TTS',common),endpoint('STT',common),
                   env('GIPHY_API_KEY'), base_url(env('VIDEO_GENERATE_URL')),env('VIDEO_API_KEY'),env('IMAGE_SIZE','1024x1024'),env('TTS_VOICE','alloy'),
                   flag('AUTO_MEDIA',False),flag('PROACTIVE_ENABLED',True),integer('QUIET_START_HOUR',0,0,23),integer('QUIET_END_HOUR',8,0,23),
                   pmin,pmax,integer('PROACTIVE_MAX_PER_DAY',3,0,20),integer('MAIN_MAX_CALLS_PER_DAY',100,1,2000),
                   integer('CHEAP_MAX_CALLS_PER_DAY',240,1,5000),integer('MEDIA_MAX_PER_DAY',5,0,100),integer('VOICE_MAX_PER_DAY',20,0,300),
                   integer('EMBEDDING_MAX_CALLS_PER_DAY',120,0,2000),integer('RECENT_MESSAGES',24,6,80),integer('SUMMARY_EVERY',18,6,100),
                   integer('MODEL_TIMEOUT_SECONDS',75,15,240),integer('DEBOUNCE_SECONDS',3,0,12),flag('NATURAL_TYPING',True),
                   integer('MAX_INPUT_CHARS',12000,1000,30000),Path(env('MEDIA_CATALOG_PATH',str(data/'media.json'))),
                   reasoning_level('MAIN_REASONING_EFFORT'),reasoning_level('CHEAP_REASONING_EFFORT'),reasoning_level('VISION_REASONING_EFFORT'),
                   integer('MAIN_MAX_OUTPUT_TOKENS',0,0,64000),integer('CHEAP_MAX_OUTPUT_TOKENS',0,0,64000),integer('VISION_MAX_OUTPUT_TOKENS',0,0,64000),
                   flag('AUTO_LEARN_MEDIA',True),flag('AUTO_REUSE_MEDIA',True),integer('MEDIA_REUSE_COOLDOWN_MINUTES',180,0,10080),integer('LEARNED_MEDIA_LIMIT',500,10,5000),integer('MEDIA_REUSE_MAX_PER_DAY',25,0,300),integer('GIF_SEARCH_MAX_PER_DAY',12,0,100),flag('AUTO_DISCOVER_GIFS',True))
