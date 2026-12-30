import asyncio, json, logging, random, re
from collections import defaultdict
from dataclasses import asdict
from .config import Settings
from .domain import State,Plan,Reply,advance_life,local_dt,local_day,now_ts,in_quiet,clipped,object_json
from .store import Store
from .providers import Providers,ProviderError,BudgetError,Media,get_catalog
from .persona import PERSONA,DIRECTOR,WRITER_RULES,SUMMARY,APPEARANCE

log=logging.getLogger(__name__)


def pack(obj): return json.dumps(obj,ensure_ascii=False,separators=(',',':'))


def format_rows(rows,tz,max_each=3500,total=22000):
    result=[]; remaining=total
    for r in reversed(rows):
        if remaining<=0: break
        text=r['content'][:min(max_each,remaining)]
        result.append({'role':r['role'],'time':local_dt(r['ts'],tz).isoformat(timespec='minutes'),'text':text})
        remaining-=len(text)+50
    return list(reversed(result))


def requested_media(text):
    s=text.casefold()
    m=re.match(r'^/(photo|gif|sticker|voice|video)(?:\s|$)',s)
    if m: return m.group(1)
    if not re.search(r'пришл|скин|отправ|покаж|сдела|сгенер|запиш|хочу|можешь|send|make|generate|show',s): return ''
    for patt,kind in [(r'селфи|фот[ок]|картин|фотограф|изображен|photo|selfie|picture','photo'),(r'гиф|gif','gif'),(r'стикер|наклейк|sticker','sticker'),(r'голосов|войс|аудио|voice','voice'),(r'видео|ролик|video','video')]:
        if re.search(patt,s): return kind
    return ''


def wants_pause(text):
    # Explicit direct opt-out, not a vague emotional inference.
    return bool(re.search(r'^(?:пожалуйста,?\s*)?(?:не пиши мне(?:\s+(?:сам|первым|больше))?|перестань писать мне|отключи инициативу|stop messaging me)[.!\s]*$',text.strip(),re.I))


class Engine:
    def __init__(self,cfg:Settings,db:Store,api:Providers,transport):
        self.cfg=cfg; self.db=db; self.api=api; self.transport=transport
        self.locks=defaultdict(asyncio.Lock); self.tasks={}; self.closed=False

    def schedule(self,chat_id,delay=None):
        if self.closed: return
        task=self.tasks.get(chat_id)
        if task and not task.done(): return
        self.tasks[chat_id]=asyncio.create_task(self._drain(chat_id,self.cfg.debounce_seconds if delay is None else delay))

    async def _drain(self,chat_id,delay):
        retry_pending=True
        try:
            # Wait for a quiet gap after the *latest* input; max one API writer per batch.
            if delay: await asyncio.sleep(delay)
            if delay:
                for _ in range(4):
                    p=self.db.profile(chat_id)
                    remain=delay-(now_ts()-p['last_user']) if p else 0
                    if remain<=0: break
                    await asyncio.sleep(remain)
            async with self.locks[chat_id]:
                for _ in range(8):
                    p=self.db.profile(chat_id)
                    if not p: break
                    rows=self.db.pending(chat_id,p['processed_id'])
                    if not rows: break
                    if not await self.turn(chat_id,rows):
                        retry_pending=False; break
                    if self.cfg.debounce_seconds: await asyncio.sleep(min(1,self.cfg.debounce_seconds))
        except asyncio.CancelledError: raise
        except Exception as exc:
            retry_pending=False
            log.warning('turn failed: %s',type(exc).__name__)
            try: await self.transport.notice(chat_id,'Не удалось обработать сообщение. Попробуй /retry.')
            except Exception: pass
        finally:
            if self.tasks.get(chat_id) is asyncio.current_task():
                self.tasks.pop(chat_id,None)
                p=self.db.profile(chat_id)
                if retry_pending and not self.closed and p and self.db.pending(chat_id,p['processed_id']): self.schedule(chat_id)

    def context(self,p,state,old,rows,facts,proactive):
        now=now_ts(); tz=p['timezone']; user_dt=local_dt(now,tz); char_dt=local_dt(now,self.cfg.character_timezone)
        old_users=[m for m in old if m['role']=='user']
        earlier=old_users[-1]['ts'] if old_users else 0
        last=earlier if rows else p['last_user']
        return {'user_name':self.cfg.name or p['name'],'relationship':self.cfg.relationship,
            'user_time':user_dt.isoformat(timespec='minutes'),'user_timezone':tz,
            'character_time':char_dt.isoformat(timespec='minutes'),'character_timezone':self.cfg.character_timezone,
            'minutes_since_previous_user_message':round(max(0,now-last)/60) if last else None,
            'simulated_life':asdict(state),'summary':p['summary'],'relevant_memories':facts,
            'recent_chat':format_rows(old,tz,1800,16000),'new_messages':format_rows(rows,tz,self.cfg.max_input_chars,22000),'initiative':proactive,
            'previous_initiative_theme':state.last_initiative,'media_available':self.media_options(p)}

    def media_options(self,p):
        if not p['media']: return []
        c=self.cfg; available=[]
        if c.image.enabled or get_catalog(c.media_catalog,'photo',''): available.append('photo')
        learned=self.db.media_count(p['chat_id'])
        if c.giphy_key or learned.get('gif') or get_catalog(c.media_catalog,'gif',''): available.append('gif')
        if learned.get('sticker') or get_catalog(c.media_catalog,'sticker',''): available.append('sticker')
        if c.speech.enabled: available.append('voice')
        if c.video_url or get_catalog(c.media_catalog,'video',''): available.append('video')
        return available

    async def find_memories(self,chat_id,query):
        vec=None
        # Skip embedding calls for tiny acknowledgements and when there are no facts yet.
        if len(query)>12 and self.cfg.embedding.enabled and (self.db.facts(chat_id,1) or self.db.conn.execute('SELECT 1 FROM episodes WHERE chat_id=? LIMIT 1',(chat_id,)).fetchone()):
            try: vec=await self.api.embed(query)
            except ProviderError: pass
        return self.db.search(chat_id,query,vec,self.cfg.embedding.model,10),self.db.episode_search(chat_id,query,vec,self.cfg.embedding.model,5)

    async def turn(self,chat_id,rows=None,proactive=False):
        rows=rows or []; p=self.db.profile(chat_id)
        if not p: return False
        ts=now_ts(); max_id=rows[-1]['id'] if rows else 0
        if rows and any(wants_pause(r['content']) for r in rows):
            self.db.update(chat_id,paused=1,proactive=0,next_proactive=0)
            await self.transport.notice(chat_id,'Инициативные сообщения остановлены. /resume — вернуть их. На твои сообщения я по-прежнему отвечаю.')
        state=advance_life(State.load(p['state']),ts,self.cfg.character_timezone)
        self.db.update(chat_id,state=state.dump())
        query='\n'.join(r['content'] for r in rows)[-12000:] if rows else f'{state.activity} {state.event} {state.last_initiative}'
        # Include already sent assistant messages even when the next user message arrived during the previous model call.
        current_ids={r['id'] for r in rows}
        old=[r for r in self.db.recent(chat_id,self.cfg.history_limit+len(rows)+10) if r['id'] not in current_ids and (r['role']=='assistant' or r['id']<=p['processed_id'])][-self.cfg.history_limit:]
        facts,episodes=await self.find_memories(chat_id,query)
        ctx=self.context(p,state,old,rows,facts,proactive)
        ctx['archived_episodes']=episodes
        candidates=self.db.media_candidates(chat_id,query,ts,self.cfg.media_reuse_cooldown*60) if p['media'] else []
        ctx['saved_media']=[{'id':m['id'],'type':m['kind'],'description':m['description'],'tags':m['tags']} for m in candidates]
        ctx['auto_reuse_media']=self.cfg.reuse_media
        before=old[0]['id'] if old else (rows[0]['id'] if rows else 0)
        ctx['archived_chat_hits']=format_rows(self.db.archive_search(chat_id,query,before),p['timezone'],800)
        plan=Plan(mood=state.mood,facts=[])
        try:
            plan=Plan.parse(await self.api.chat('cheap',DIRECTOR,pack(ctx),900),state.mood)
        except ProviderError:
            # Main still writes dialogue if cheap controller is unavailable. Proactive sends are skipped.
            if proactive: return False
        if proactive and not plan.initiative: return False
        state.mood=plan.mood
        if plan.event: state.event=plan.event
        self.db.update(chat_id,state=state.dump())
        available=ctx['media_available']; requested=requested_media(query) if rows else ''
        action=requested or (plan.media if plan.explicit_media and not proactive else 'none')
        if action=='none' and p['voice'] and 'voice' in available and not proactive: action='voice'
        saved=next((m for m in candidates if m['id']==plan.media_id and m['kind']==plan.media),None)
        if action=='none' and self.cfg.reuse_media and saved: action=plan.media
        if action=='none' and self.cfg.auto_discover_gifs and self.cfg.giphy_key and plan.media=='gif' and 'gif' in available and not saved and random.random()<0.30: action='gif'
        if action=='none' and self.cfg.auto_media and plan.media in available and random.random()<0.35: action=plan.media
        # A chosen saved item must match the actual requested kind. Explicit requests may bypass cooldown.
        if saved and (saved['kind']!=action or (not self.cfg.reuse_media and not requested and not plan.explicit_media)): saved=None
        if action in ('gif','sticker') and not saved and (requested or plan.explicit_media):
            matches=self.db.media_candidates(chat_id,plan.media_query or query,ts,0,action,1)
            saved=matches[0] if matches else None
        unavailable=action!='none' and action not in available
        if unavailable: action='none'
        if proactive:
            # Check again after cheap model: a new real message wins over an unsolicited one.
            fresh=self.db.profile(chat_id)
            if fresh['paused'] or not fresh['proactive'] or fresh['last_user']!=p['last_user'] or self.db.pending(chat_id,fresh['processed_id']): return False
        ctx['plan']={'saved_media_selected':{'type':saved['kind'],'description':saved['description']} if saved else None,'mood':plan.mood,'direction':plan.direction,'event':state.event,'media_to_attempt':action,'requested_media_unavailable':unavailable}
        try:
            async with self.transport.typing(chat_id):
                answer=Reply.parse(await self.api.chat('main',PERSONA+'\n\n'+WRITER_RULES,pack(ctx),1300))
        except BudgetError:
            if not proactive: await self.transport.notice(chat_id,'Дневной лимит основной модели исчерпан. /budget — счётчики. Попробуй /retry позже.')
            return False
        except ProviderError:
            if not proactive: await self.transport.notice(chat_id,'Основная модель временно недоступна. Сообщения сохранены; /retry — повторить.')
            return False
        if not answer.messages:
            if not proactive: await self.transport.notice(chat_id,'Модель вернула пустой ответ. /retry — повторить.')
            return False
        if proactive:
            fresh=self.db.profile(chat_id)
            if fresh['paused'] or not fresh['proactive'] or fresh['last_user']!=p['last_user']: return False
        if rows and plan.reaction and random.random()<0.55:
            try: await self.transport.react(chat_id,rows[-1]['telegram_id'],plan.reaction)
            except Exception: pass
        # Main output is sent first. Successful sends are persisted individually.
        sent=False
        try:
            for i,text in enumerate(answer.messages):
                if i and self.cfg.typing_delay:
                    async with self.transport.typing(chat_id): await asyncio.sleep(min(3.0,max(0.45,len(text)/65+random.uniform(0.1,0.7))))
                await self.transport.text(chat_id,text)
                self.db.add_message(chat_id,'assistant',text,now_ts())
                if not sent:
                    sent=True
                    self.db.update(chat_id,last_bot=now_ts(),**({'processed_id':max_id} if max_id else {}))
                    if proactive:
                        next_ts=now_ts()+random.randint(self.cfg.proactive_min_minutes,self.cfg.proactive_max_minutes)*60
                        self.db.record_initiative(chat_id,local_day(now_ts(),p['timezone']),now_ts(),next_ts)
                        state.last_initiative=clipped(plan.direction or state.activity,200)
                        self.db.update(chat_id,state=state.dump())
        except Exception as exc:
            log.warning('telegram send failed: %s',type(exc).__name__)
            if not sent: return False
        if action!='none' and sent:
            try:
                async with self.transport.typing(chat_id):
                    if saved:
                        self.api.reserve('media_reuse',self.cfg.media_reuse_daily)
                        media=Media(action,saved['file_id'],saved_id=saved['id'])
                    else: media=await self.make_media(action,plan.media_query or query,' '.join(answer.messages))
                caption=answer.caption
                if action in {'photo','video'} and isinstance(media.content,bytes) and caption:
                    caption=caption[:600]
                sent_media=await self.transport.media(chat_id,media,caption)
                if media.saved_id: self.db.media_used(chat_id,media.saved_id,now_ts())
                elif self.cfg.learn_media and action in ('gif','sticker') and sent_media:
                    obj=getattr(sent_media,'animation' if action=='gif' else 'sticker',None)
                    if obj:
                        mid=self.db.learn_media(chat_id,action,obj.file_unique_id,obj.file_id,caption,plan.media_query or query[:500],now_ts(),self.cfg.learned_media_limit)
                        if mid: self.db.media_used(chat_id,mid,now_ts())
                self.db.add_message(chat_id,'assistant',f'[Отправлен {action}. {caption}]',now_ts())
            except Exception as exc:
                log.warning('media failed: %s',type(exc).__name__)
                if requested or plan.explicit_media:
                    try: await self.transport.notice(chat_id,'Медиа не отправилось: проверь подключённый API, каталог или дневной лимит.')
                    except Exception: pass
        elif unavailable and requested:
            await self.transport.notice(chat_id,'Этот тип медиа пока не подключён или выключен. /status — доступные возможности.')
        if rows and sent:
            await self.remember_facts(chat_id,plan.facts or [])
        if sent: await self.maybe_summary(chat_id)
        return sent

    async def make_media(self,kind,query,answer):
        c=self.cfg
        if kind=='voice': return await self.api.speech(answer)
        catalog=get_catalog(c.media_catalog,kind,query)
        if kind=='photo' and c.image.enabled:
            return await self.api.image(APPEARANCE+'Scene requested/imagined: '+query[:950])
        if catalog:
            self.api.reserve('media',c.media_daily); return catalog
        if kind=='gif': return await self.api.gif(query)
        if kind=='video': return await self.api.video(APPEARANCE+query[:700])
        raise ProviderError('no media configured')

    async def remember_facts(self,chat_id,facts):
        for key,value in facts[:6]:
            # Defense in depth: don't store apparent credentials, even if a model suggests doing so.
            if re.search(r'password|api[_ -]?key|secret|token|парол|токен|кредитн|bank card',key+' '+value,re.I): continue
            existing=next((f for f in self.db.facts(chat_id,1000) if f['key']==key),None)
            if existing and existing['value']==value: continue
            mid=self.db.add_fact(chat_id,key,value,now_ts())
            if self.cfg.embedding.enabled:
                try:
                    vec=await self.api.embed(key+': '+value)
                    if vec: self.db.set_embedding(chat_id,mid,vec,self.cfg.embedding.model)
                except ProviderError: pass

    async def maybe_summary(self,chat_id):
        p=self.db.profile(chat_id)
        if not p: return
        rows=self.db.summary_batch(chat_id,p['summary_cursor'],keep=min(12,self.cfg.history_limit),threshold=self.cfg.summary_every)
        if not rows: return
        try:
            raw=await self.api.chat('cheap',SUMMARY,pack({'previous_summary':p['summary'],'messages':format_rows(rows,p['timezone'],1000,33000)}),1600)
            data=object_json(raw); summary=clipped(data.get('summary'),4000)
            episode=clipped(data.get('episode'),1500)
            if not summary and not data: summary=clipped(raw,4000)
            if not episode: episode='; '.join(r['content'][:200] for r in rows[-6:])[:1500]
            if summary:
                vec=None
                if self.cfg.embedding.enabled:
                    try: vec=await self.api.embed(episode)
                    except ProviderError: pass
                self.db.add_episode(chat_id,rows[0]['id'],rows[-1]['id'],episode,now_ts(),vec,self.cfg.embedding.model)
                self.db.update(chat_id,summary=summary,summary_cursor=rows[-1]['id'])
        except ProviderError: pass

    async def tick(self,ts=None):
        ts=ts or now_ts()
        for p in self.db.profiles():
            cid=p['chat_id']
            if cid not in self.cfg.admin_ids: continue
            # Simulate routine transitions without API spending, even without messages.
            if not self.locks[cid].locked():
                state=State.load(p['state']); old_slot,old_mood=state.slot,state.mood
                state=advance_life(state,ts,self.cfg.character_timezone)
                if state.slot!=old_slot or state.mood!=old_mood: self.db.update(cid,state=state.dump())
            if p['paused'] or not p['proactive'] or not self.cfg.proactive_daily: continue
            # Never chase unanswered messages, and don't send until the user has actually chatted.
            if not p['last_user'] or p['last_proactive']>p['last_user']: continue
            if self.db.pending(cid,p['processed_id']) or cid in self.tasks or self.locks[cid].locked(): continue
            dt=local_dt(ts,p['timezone'])
            if in_quiet(dt.hour,self.cfg.quiet_start,self.cfg.quiet_end): continue
            if self.db.initiative_count(cid,dt.date().isoformat())>=self.cfg.proactive_daily: continue
            if not p['next_proactive']:
                base=max(p['last_user'],p['last_bot'],ts-60)
                self.db.update(cid,next_proactive=base+random.randint(self.cfg.proactive_min_minutes,self.cfg.proactive_max_minutes)*60)
                continue
            if ts<p['next_proactive'] or ts-max(p['last_user'],p['last_bot'])<self.cfg.proactive_min_minutes*60: continue
            async with self.locks[cid]:
                # Advance due time before calling providers: failures don't retry every minute.
                self.db.update(cid,next_proactive=ts+random.randint(self.cfg.proactive_min_minutes,self.cfg.proactive_max_minutes)*60)
                await self.turn(cid,proactive=True)

    async def scheduler(self):
        while not self.closed:
            try: await self.tick()
            except asyncio.CancelledError: raise
            except Exception as exc: log.warning('scheduler failure: %s',type(exc).__name__)
            await asyncio.sleep(45)

    async def close(self):
        self.closed=True
        for task in list(self.tasks.values()): task.cancel()
        await asyncio.gather(*list(self.tasks.values()),return_exceptions=True)
