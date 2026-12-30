from __future__ import annotations
import asyncio, contextlib, io, json, logging, os, re
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from aiogram import Bot, Dispatcher, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.types import Message, BotCommand, BufferedInputFile, ReactionTypeEmoji, ErrorEvent
from dotenv import load_dotenv
from PIL import Image, UnidentifiedImageError
from .config import Settings
from .domain import State,now_ts,local_day,local_dt,clipped
from .providers import Providers,ProviderError,Media
from .store import Store
from .engine import Engine

log=logging.getLogger(__name__)


class TelegramTransport:
    def __init__(self,bot,cfg): self.bot=bot; self.cfg=cfg
    async def text(self,chat_id,text): return await self.bot.send_message(chat_id,text[:4000])
    async def notice(self,chat_id,text): return await self.bot.send_message(chat_id,'⚙️ '+text[:3900])
    async def react(self,chat_id,message_id,emoji):
        if message_id: await self.bot.set_message_reaction(chat_id=chat_id,message_id=message_id,reaction=[ReactionTypeEmoji(emoji=emoji)])

    @contextlib.asynccontextmanager
    async def typing(self,chat_id):
        if not self.cfg.typing_delay:
            yield; return
        async def pulse():
            while True:
                try: await self.bot.send_chat_action(chat_id,ChatAction.TYPING)
                except Exception: pass
                await asyncio.sleep(4)
        t=asyncio.create_task(pulse())
        try: yield
        finally:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError): await t

    async def media(self,chat_id,media:Media,caption=''):
        obj=BufferedInputFile(media.content,filename=media.filename or 'asset.bin') if isinstance(media.content,bytes) else media.content
        if media.kind=='photo': return await self.bot.send_photo(chat_id,obj,caption=caption[:1000] or None)
        elif media.kind=='gif': return await self.bot.send_animation(chat_id,obj,caption=caption[:1000] or None)
        elif media.kind=='sticker': return await self.bot.send_sticker(chat_id,obj)
        elif media.kind=='video': return await self.bot.send_video(chat_id,obj,caption=caption[:1000] or None,supports_streaming=True)
        elif media.kind=='voice': return await self.bot.send_voice(chat_id,obj,caption=caption[:1000] or None)
        elif media.kind=='audio': return await self.bot.send_audio(chat_id,obj,caption=caption[:1000] or None)
        else: raise ValueError('invalid media type')

    async def download(self,file_id,size,max_bytes):
        if size and size>max_bytes: raise ProviderError('Telegram file exceeds size limit')
        f=await self.bot.get_file(file_id)
        if not f.file_path or (f.file_size and f.file_size>max_bytes): raise ProviderError('file unavailable or too large')
        out=io.BytesIO()
        await self.bot.download_file(f.file_path,destination=out,timeout=30)
        data=out.getvalue()
        if not data or len(data)>max_bytes: raise ProviderError('file unavailable or too large')
        return data


HELP='''Это личный фанатский AI-чат с вымышленным Сатору. Можно просто писать, отправлять фотографии и голосовые (если подключены нужные API).

Управление:
/status — время, настроение, доступные медиа
/last_vision — последний результат анализа изображения
/pause — остановить инициативные сообщения
/resume — снова разрешить инициативу
/proactive on|off — то же переключение
/media on|off — разрешить/выключить исходящие медиа
/voice on|off — голосовые ответы вместе с текстом
/timezone Asia/Bangkok — изменить часовой пояс
/budget — дневной расход запросов (не доллары)
/memory — сохранённые факты
/remember текст — записать факт вручную
/forget ID — удалить отдельный факт (не исходную историю)
/export — скачать историю и память
/reset confirm — удалить всю историю и состояние
/retry — повторить неотвеченные сообщения
/photo описание, /gif запрос, /sticker запрос, /voice запрос, /video запрос — попросить медиа
/library — автоматически запомненные стикеры и GIF
/forget_media ID — удалить сохранённый стикер/GIF
/save_media теги — вручную добавить или уточнить метки файла
/id — твой Telegram ID

/stop — псевдоним /pause. Обычные ответы продолжают работать.''' 


def normalize_vision_image(raw:bytes):
    """Decode a real raster image, including WebP, and send lossless PNG for gateway compatibility."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width*im.height>25_000_000: raise ProviderError('изображение слишком большое')
            im.seek(0); im.thumbnail((1536,1536))
            # Composite transparency on neutral light background so sticker outlines remain legible.
            if im.mode in ('RGBA','LA') or 'transparency' in im.info:
                rgba=im.convert('RGBA'); background=Image.new('RGBA',rgba.size,(244,244,244,255)); background.alpha_composite(rgba); im=background.convert('RGB')
            else: im=im.convert('RGB')
            out=io.BytesIO(); im.save(out,format='PNG',optimize=False)
            data=out.getvalue()
            if len(data)>8_000_000: raise ProviderError('изображение слишком большое после преобразования')
            return data,'image/png'
    except (OSError,UnidentifiedImageError,ValueError) as exc:
        raise ProviderError('не удалось декодировать изображение') from None


async def observe(message:Message,cfg:Settings,api:Providers,transport:TelegramTransport):
    caption=message.caption or ''
    if message.text: return message.text[:cfg.max_input_chars]
    label='[Вложение без текстового описания]'; attach=None; source='изображение'; fallback=None; is_visual=False
    if message.photo:
        label='[Получена фотография]'; attach=message.photo[-1]; is_visual=True
    elif message.document and message.document.mime_type in {'image/jpeg','image/png','image/webp'}:
        label='[Получен файл изображения]'; attach=message.document; is_visual=True
    elif message.sticker:
        st=message.sticker; is_visual=True
        label=f'[Получен стикер; эмодзи: {st.emoji or "не указан"}]'
        if not st.is_animated and not st.is_video:
            attach=st; fallback=st.thumbnail; source='оригинал статического стикера'
        else:
            attach=st.thumbnail; source='миниатюра анимированного/видео-стикера'
    elif message.animation:
        label='[Получена GIF-анимация; доступна миниатюра]'; attach=message.animation.thumbnail; source='миниатюра GIF'; is_visual=True
    elif message.video:
        label='[Получено видео; доступна только миниатюра, не полный ролик]'; attach=message.video.thumbnail; source='миниатюра видео'; is_visual=True
    elif message.video_note:
        label='[Получено видеосообщение; доступна только миниатюра]'; attach=message.video_note.thumbnail; source='миниатюра видеосообщения'; is_visual=True
    elif message.voice or message.audio:
        audio=message.voice or message.audio
        label='[Получено голосовое/аудио; расшифровка недоступна]'
        if cfg.stt.enabled:
            try:
                raw=await transport.download(audio.file_id,audio.file_size,15_000_000)
                filename=getattr(audio,'file_name',None) or 'voice.ogg'
                transcription=await api.transcribe(raw,filename)
                if transcription: label='[Расшифровка голосового пользователя] '+transcription
            except Exception as exc: log.info('transcription unavailable: %s',type(exc).__name__)
        return (label+'\n'+caption)[:cfg.max_input_chars]
    if is_visual:
        if not cfg.vision.enabled: label+=' [Зрение: VISION_MODEL не подключена]'
        elif not attach: label+=' [Зрение: отсутствует миниатюра, полный анимированный файл не анализируется]'
        else:
            try:
                try:
                    raw=await transport.download(attach.file_id,attach.file_size,8_000_000)
                    image_data,mime=normalize_vision_image(raw)
                except Exception:
                    if not fallback: raise
                    raw=await transport.download(fallback.file_id,fallback.file_size,8_000_000)
                    image_data,mime=normalize_vision_image(raw); source='миниатюра статического стикера'
                description=await api.describe(image_data,mime,caption)
                if description: label+='\n[Источник зрения: '+source+']\n[Наблюдение модели зрения, может ошибаться] '+description
                else: label+=' [Зрение: модель вернула пустое описание]'
            except ProviderError as exc:
                log.info('vision unavailable: %s',type(exc).__name__); label+=' [Зрение: '+str(exc)[:150]+']'
            except Exception as exc:
                log.info('vision unavailable: %s',type(exc).__name__); label+=' [Зрение: не удалось получить изображение из Telegram]'

    return (label+'\n'+caption)[:cfg.max_input_chars]


def save_catalog(path:Path,entry):
    path.parent.mkdir(parents=True,exist_ok=True)
    try: items=json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError: items=[]
    if not isinstance(items,list): raise ValueError('catalog must be a JSON list')
    items=[x for x in items if not (isinstance(x,dict) and x.get('file_id')==entry['file_id'])]
    items.append(entry)
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(items[-2000:],ensure_ascii=False,indent=2),encoding='utf-8'); os.replace(tmp,path)


def make_router(cfg,db,api,engine,transport):
    router=Router(); intake_locks=defaultdict(asyncio.Lock)

    @router.error()
    async def handle_error(event:ErrorEvent):
        log.warning('Telegram update failed: %s',type(event.exception).__name__)
        return True

    @router.message()
    async def receive(message:Message):
        if message.chat.type!=ChatType.PRIVATE or not message.from_user or message.from_user.is_bot: return
        cid=message.chat.id; uid=message.from_user.id
        raw=(message.text or '').strip(); cmd,_,arg=raw.partition(' ')
        cmd=cmd.split('@')[0].lower(); arg=arg.strip()
        if cmd=='/id':
            await message.answer(f'Tвой Telegram ID: {uid}'); return
        if uid not in cfg.admin_ids or cid!=uid:
            await message.answer('Этот личный бот закрыт. Для настройки доступа используй /id и передай ID владельцу.'); return
        async with intake_locks[cid]:
            p=db.ensure(cid,message.from_user.first_name or '',cfg.timezone,cfg.proactive,now_ts())
            if cmd in {'/start','/help'}:
                await message.answer(('Готово. Теперь можешь написать Сатору обычное сообщение.\n\n' if cmd=='/start' else '')+HELP); return
            if cmd in {'/pause','/stop'} or (cmd=='/proactive' and arg=='off'):
                db.update(cid,paused=1,proactive=0,next_proactive=0); await message.answer('Инициативные сообщения на паузе. /resume — вернуть.'); return
            if cmd=='/resume' or (cmd=='/proactive' and arg=='on'):
                db.update(cid,paused=0,proactive=1,next_proactive=0,last_proactive=0); await message.answer('Инициатива включена. Бот будет учитывать тихие часы и лимиты.'); return
            if cmd in {'/pause','/stop','/resume','/proactive','/media','/voice','/timezone','/reset','/forget','/remember'} and not (cmd=='/voice' and arg not in {'on','off',''}):
                async with engine.locks[cid]:
                    p=db.profile(cid)
                    if cmd=='/proactive': await message.answer('Используй /proactive on или /proactive off.'); return
                    if cmd in {'/media','/voice'} and arg in {'on','off'}:
                        fieldname=cmd[1:]; db.update(cid,**{fieldname:int(arg=='on')}); await message.answer(f'{fieldname}: {arg}'); return
                    if cmd=='/media': await message.answer('Используй /media on или /media off.'); return
                    if cmd=='/timezone':
                        try: ZoneInfo(arg)
                        except (ZoneInfoNotFoundError,ValueError): await message.answer('Например: /timezone Asia/Bangkok'); return
                        db.update(cid,timezone=arg,next_proactive=0); await message.answer(f'Часовой пояс: {arg}'); return
                    if cmd=='/reset':
                        if arg!='confirm': await message.answer('Это удалит историю, факты, саммарайз и состояние без возможности восстановления. Для подтверждения: /reset confirm'); return
                        db.reset(cid); db.ensure(cid,message.from_user.first_name or '',cfg.timezone,False,now_ts()); await message.answer('История и состояние удалены. Инициатива выключена.'); return
                    if cmd=='/forget':
                        try: mid=int(arg)
                        except ValueError: await message.answer('Используй /forget ID из /memory.'); return
                        await message.answer('Факт удалён из списка. Он ещё может находиться в старой переписке или саммарайзе.' if db.forget(cid,mid) else 'Факт не найден.'); return
                    if cmd=='/remember':
                        if not arg: await message.answer('Используй /remember текст. Не записывай токены и пароли.'); return
                        await engine.remember_facts(cid,[(f'manual_{int(now_ts()*1000)}',arg[:500])]); await message.answer('Запрос на запись обработан. Проверь /memory.'); return
            if cmd=='/status':
                p=db.profile(cid); st=State.load(p['state']); options=engine.media_options(p)
                await message.answer(f'Твоё время: {local_dt(now_ts(),p["timezone"]):%d.%m %H:%M} ({p["timezone"]})\nТокио: {local_dt(now_ts(),cfg.character_timezone):%d.%m %H:%M}\nНастроение (симуляция): {st.mood}\nЗанятие: {st.activity}\nИнициатива: {"вкл" if p["proactive"] and not p["paused"] else "выкл"}\nТихие часы: {cfg.quiet_start:02d}:00–{cfg.quiet_end:02d}:00\nМедиа: {", ".join(options) or "не подключены"}\nЗрение: {"вкл" if cfg.vision.enabled else "выкл"}\nРаспознавание голоса: {"вкл" if cfg.stt.enabled else "выкл"}\nВекторная память: {"вкл" if cfg.embedding.enabled else "выкл"}'); return
            if cmd=='/last_vision':
                rows=db.recent(cid,80)
                item=next((r for r in reversed(rows) if r['role']=='user' and ('[Наблюдение модели зрения' in r['content'] or '[Зрение:' in r['content'])),None)
                await message.answer('Модель зрения: '+(cfg.vision.model if cfg.vision.enabled else 'не подключена')+'\n'+(item['content'][:2500] if item else 'Пока нет результата. Пришли фото или стикер.')); return
            if cmd=='/budget':
                d=local_day(now_ts(),cfg.timezone); counts=db.counts(d)
                caps={'main':cfg.main_daily,'cheap':cfg.cheap_daily,'embedding':cfg.embedding_daily,'media':cfg.media_daily,'media_reuse':cfg.media_reuse_daily,'gif_search':cfg.gif_search_daily,'voice':cfg.speech_daily}
                await message.answer(f'Запросы за {d}:\n'+'\n'.join(f'{k}: {counts.get(k,0)}/{v}' for k,v in caps.items())+'\nЭто лимиты попыток, не счёт в валюте.'); return
            if cmd=='/memory':
                facts=db.facts(cid,35,public=True)
                txt='\n'.join(f'#{f["id"]} {f["key"]}: {f["value"]}' for f in facts)
                if not txt: await message.answer('Пока нет отдельных фактов; история всё равно сохраняется.')
                else:
                    for i in range(0,len(txt),3500): await message.answer(txt[i:i+3500])
                return
            if cmd=='/export':
                payload=json.dumps(db.export(cid),ensure_ascii=False,indent=2).encode()
                if len(payload)>45_000_000: await message.answer('Экспорт слишком большой для Telegram. Скачай резервную копию базы через хостинг.'); return
                await message.answer_document(BufferedInputFile(payload,filename='satoru-private-memory.json'),caption='Личные данные. Не публикуй этот файл.'); return
            if cmd=='/retry':
                if db.pending(cid,p['processed_id']): engine.schedule(cid,0); await message.answer('Повторяю обработку сохранённых сообщений.')
                else: await message.answer('Неотвеченных сообщений нет.'); return
                return
            if cmd=='/library':
                entries=db.media_list(cid,35); counts=db.media_count(cid)
                head=f'Автоматическая медиатека: стикеры {counts.get("sticker",0)}, GIF {counts.get("gif",0)}.\n'
                txt=head+'\n'.join(f'#{m["id"]} {m["kind"]}: {(m["description"] or m["tags"])[:120]}' for m in entries)
                for i in range(0,len(txt),3500): await message.answer(txt[i:i+3500])
                return
            if cmd=='/forget_media':
                try: mid=int(arg)
                except ValueError: await message.answer('Укажи ID из /library.'); return
                await message.answer('Удалено из медиатеки.' if db.forget_media(cid,mid) else 'Файл не найден.'); return
            if cmd=='/save_media':
                src=message.reply_to_message
                entry=None
                if src:
                    for kind,obj in [('sticker',src.sticker),('gif',src.animation),('video',src.video),('photo',src.photo[-1] if src.photo else None)]:
                        if obj:
                            if kind in ('sticker','gif'):
                                db.learn_media(cid,kind,obj.file_unique_id,obj.file_id,arg, arg,now_ts(),cfg.learned_media_limit)
                                await message.answer(f'Добавлено в личную медиатеку: {kind}.'); return
                            entry={'type':kind,'file_id':obj.file_id,'tags':arg.split()[:20]}; break
                if not entry: await message.answer('Ответь командой /save_media funny cute на загруженный стикер, GIF, видео или фото.'); return
                try: save_catalog(cfg.media_catalog,entry)
                except (OSError,ValueError) as exc: await message.answer('Не удалось записать частный каталог. Проверь папку данных.'); return
                await message.answer(f'Добавлено в частный каталог: {entry["type"]}.'); return
            if raw.startswith('/') and cmd not in {'/photo','/gif','/sticker','/voice','/video'}:
                await message.answer('Неизвестная команда. /help — список.'); return
            # Duplicate Telegram update costs no vision call.
            if db.conn.execute('SELECT 1 FROM messages WHERE chat_id=? AND telegram_id=?',(cid,message.message_id)).fetchone(): return
            asset=message.sticker or message.animation
            kind='sticker' if message.sticker else 'gif'
            cached=None
            if cfg.learn_media and asset:
                cached=next((m for m in db.media_list(cid,cfg.learned_media_limit,kind) if m['unique_id']==asset.file_unique_id),None)
            static_sticker=bool(message.sticker and not message.sticker.is_animated and not message.sticker.is_video)
            if cached and '[Наблюдение модели зрения' in cached['description'] and (not static_sticker or '[Источник зрения: оригинал статического стикера]' in cached['description']):
                text=cached['description']+'\n'+(message.caption or '')
            else: text=await observe(message,cfg,api,transport)
            if cfg.learn_media and asset:
                tags=' '.join(str(x) for x in (getattr(asset,'emoji',''),getattr(asset,'set_name',''),getattr(asset,'file_name',''),message.caption or '') if x)
                db.learn_media(cid,kind,asset.file_unique_id,asset.file_id,text,tags,now_ts(),cfg.learned_media_limit)
            # Preserve slash media commands as literal explicit media requests.
            ts=message.date.timestamp() if message.date else now_ts()
            if db.add_user(cid,text,ts,message.message_id): engine.schedule(cid)
    return router


async def main():
    load_dotenv(); cfg=Settings.from_env(); db=Store(cfg.db_path)
    bot=Bot(cfg.token); api=Providers(cfg,db); transport=TelegramTransport(bot,cfg); engine=Engine(cfg,db,api,transport)
    dp=Dispatcher(); dp.include_router(make_router(cfg,db,api,engine,transport))
    schedule_task=None
    try:
        if not cfg.admin_ids: log.warning('No allowed Telegram IDs. Only /id is available.')
        await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands([BotCommand(command=c,description=d) for c,d in [('start','Начать'),('help','Команды'),('id','Мой Telegram ID'),('status','Состояние'),('pause','Пауза инициативы'),('resume','Включить инициативу'),('memory','Память'),('budget','Лимиты'),('photo','Попросить фото'),('gif','Попросить GIF'),('library','Личная медиатека'),('retry','Повторить')]])
        for p in db.profiles():
            if p['chat_id'] in cfg.admin_ids and now_ts()-p['last_user']<86400 and db.pending(p['chat_id'],p['processed_id']): engine.schedule(p['chat_id'],4)
        schedule_task=asyncio.create_task(engine.scheduler())
        log.info('Bot started. Database: %s',cfg.db_path)
        await dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types(),close_bot_session=False)
    finally:
        if schedule_task:
            schedule_task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await schedule_task
        await engine.close(); await api.close(); await bot.session.close(); db.close()


def run():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    for name in ('httpx','httpcore','aiogram.event','aiogram.dispatcher'): logging.getLogger(name).setLevel(logging.WARNING)
    try: asyncio.run(main())
    except KeyboardInterrupt: pass
    except Exception as exc:
        # Do not dump HTTP URLs, request payloads, private messages or secrets to hosting logs.
        log.error('Startup/runtime failure: %s',str(exc) if isinstance(exc,ValueError) and not str(exc).startswith('Token') else type(exc).__name__)
        raise SystemExit(1) from None
