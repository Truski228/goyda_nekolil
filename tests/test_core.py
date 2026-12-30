import asyncio, contextlib, io, json, os, tempfile, unittest
from types import SimpleNamespace
from PIL import Image
from satoru.app import observe
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
import httpx
from satoru.config import Settings, Endpoint
from satoru.domain import Plan, Reply, State, advance_life, in_quiet, local_day, now_ts
from satoru.store import Store
from satoru.providers import Providers, ProviderError, BudgetError, get_catalog
from satoru.engine import Engine, requested_media, wants_pause


def config(**kwargs):
    with patch.dict(os.environ,{'BOT_TOKEN':'12345:dummy','ALLOWED_TELEGRAM_IDS':'42,43','AI_BASE_URL':'https://example.test/v1','AI_API_KEY':'test-only','MAIN_MODEL':'expensive','CHEAP_MODEL':'budget','NATURAL_TYPING':'false','DEBOUNCE_SECONDS':'0','QUIET_START_HOUR':'0','QUIET_END_HOUR':'0','DATA_DIR':'./data'},clear=True):
        return replace(Settings.from_env(),**kwargs)


class Core(unittest.TestCase):
    def test_config_separate_keys(self):
        with patch.dict(os.environ,{'BOT_TOKEN':'12345:dummy','AI_BASE_URL':'https://a.test/v1','AI_API_KEY':'secret','MAIN_MODEL':'main','CHEAP_MODEL':'cheap','MAIN_BASE_URL':'https://b.test/v1'},clear=True):
            c=Settings.from_env()
            self.assertEqual(c.main.key,''); self.assertEqual(c.cheap.key,'secret'); self.assertFalse(c.vision.enabled)
            self.assertNotIn('secret',repr(c))
    def test_parsing_robust(self):
        p=Plan.parse('```json\n{"mood":{},"media":[],"reaction":{},"facts":[{}, {"key":"food","value":"tea","confirmed":true}]}\n```')
        self.assertEqual(p.facts,[('food','tea')]); self.assertEqual(p.media,'none'); self.assertEqual(p.mood,'playful')
        self.assertEqual(Reply.parse('{"messages":["м?","привет"]}').messages,['м?','привет'])
        self.assertEqual(Reply.parse('hello').messages,['hello']); self.assertEqual(Reply.parse('{"x":1}').messages,[])
        self.assertEqual(State.load('{"mood":[]}').mood,'playful')
    def test_quiet_and_requests(self):
        self.assertTrue(in_quiet(23,22,8)); self.assertTrue(in_quiet(3,22,8)); self.assertFalse(in_quiet(10,22,8)); self.assertFalse(in_quiet(0,0,0))
        self.assertEqual(requested_media('скинь селфи!'),'photo'); self.assertEqual(requested_media('/gif silly'),'gif')
        self.assertEqual(requested_media('привет как дела'),''); self.assertTrue(wants_pause('не пиши мне первым!'))
    def test_learned_media_isolation_dedup_cooldown(self):
        db=Store(':memory:'); ts=now_ts()
        for cid in (42,43): db.ensure(cid,'tester','Asia/Bangkok',True,ts)
        a=db.learn_media(42,'gif','uniq','old','кот смеётся','смех',ts)
        self.assertEqual(a,db.learn_media(42,'gif','uniq','new','кот смеётся','смех',ts+1))
        db.learn_media(43,'gif','uniq','other','кот','',ts)
        self.assertEqual(db.media_candidates(42,'смех',ts+2)[0]['file_id'],'new')
        db.media_used(42,a,ts+2)
        self.assertEqual(db.media_candidates(42,'смех',ts+3,180),[])
        self.assertEqual(db.media_count(42),{'gif':1}); self.assertEqual(db.media_count(43),{'gif':1})
        self.assertFalse(db.forget_media(43,a)); db.reset(42); self.assertEqual(db.media_count(42),{})
        db.close()
    def test_catalog(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'media.json'; path.write_text(json.dumps([{'type':'sticker','file_id':'id1','tags':['cute']},{'type':'sticker','file_id':'id2','tags':['funny']}]))
            self.assertEqual(get_catalog(path,'sticker','funny').content,'id2'); self.assertIsNone(get_catalog(path,'video',''))
    def test_persistence_isolation_search_budget(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.db'; db=Store(path); t=now_ts()
            for cid in [42,43]: db.ensure(cid,'tester','Asia/Bangkok',True,t)
            self.assertTrue(db.add_user(42,'Люблю шоколад и карамель',t,1)); self.assertIsNone(db.add_user(42,'duplicate',t,1))
            db.add_user(43,'шоколад другого бота',t,1)
            mid=db.add_fact(42,'dessert','шоколад',t,[1,0],'v1'); db.add_fact(42,'dessert','карамель',t,[1,0],'v1')
            self.assertEqual(db.search(42,'карамель',[1,0],'v1')[0]['value'],'карамель'); self.assertEqual(db.facts(43),[])
            self.assertEqual(len(db.archive_search(42,'шоколад',100)),1)
            db.add_episode(42,1,2,'обсуждали десерт',t,[1,0],'v1'); self.assertTrue(db.episode_search(42,'десерт',[1,0],'v1'))
            self.assertTrue(db.claim('2026-01-01','main',1)); self.assertFalse(db.claim('2026-01-01','main',1)); db.close()
            db=Store(path); self.assertEqual(db.profile(42)['name'],'tester'); self.assertEqual(db.counts('2026-01-01')['main'],1)
            db.reset(42); self.assertIsNone(db.profile(42)); self.assertEqual(db.archive_search(42,'шоколад',100),[]); self.assertTrue(db.profile(43)); db.close()


class FakeAPI:
    def __init__(self,fail_cheap=False): self.calls=[]; self.fail_cheap=fail_cheap
    async def chat(self,kind,system,user,max_tokens):
        self.calls.append((kind,user))
        if kind=='cheap':
            if self.fail_cheap: raise ProviderError('fake')
            if 'модуль долговременной памяти' in system: return json.dumps({'summary':'общий итог','episode':'эпизод'})
            return json.dumps({'mood':'warm','direction':'пошути','facts':[{'key':'food','value':'cake','confirmed':True}],'initiative':True})
        return json.dumps({'messages':['м?','ну привет'], 'caption':''})
    async def embed(self,text): return [1,0]
    def reserve(self,*args): pass


class FakeTransport:
    def __init__(self): self.sent=[]
    @contextlib.asynccontextmanager
    async def typing(self,cid): yield
    async def text(self,cid,text): self.sent.append(('text',cid,text))
    async def notice(self,cid,text): self.sent.append(('notice',cid,text))
    async def react(self,*args): self.sent.append(('react',*args))
    async def media(self,*args): self.sent.append(('media',*args))


class Pipeline(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg=config(); self.db=Store(':memory:'); self.t=FakeTransport(); self.api=FakeAPI(); self.e=Engine(self.cfg,self.db,self.api,self.t)
        self.db.ensure(42,'tester','Asia/Bangkok',True,now_ts())
    async def asyncTearDown(self): await self.e.close(); self.db.close()
    async def test_batch_only_one_expensive_call(self):
        ts=now_ts(); self.db.add_user(42,'люблю торт',ts,10); self.db.add_user(42,'а ты?',ts,11)
        rows=self.db.pending(42,0); self.assertTrue(await self.e.turn(42,rows))
        self.assertEqual([k for k,_ in self.api.calls],['cheap','main']); self.assertEqual(len(self.t.sent),2)
        self.assertEqual(self.db.pending(42,self.db.profile(42)['processed_id']),[])
        self.assertEqual(self.db.facts(42)[0]['value'],'cake')
        ctx=json.loads(self.api.calls[-1][1]); self.assertIn('user_time',ctx); self.assertEqual(len(ctx['new_messages']),2)
    async def test_contextual_media_reuse_no_generator(self):
        ts=now_ts(); mid=self.db.learn_media(42,'sticker','u','telegram-file','laughing cat','смех',ts)
        old_chat=self.api.chat
        async def chat(kind,system,user,max_tokens):
            if kind=='cheap':
                self.api.calls.append((kind,user))
                self.assertEqual(json.loads(user)['saved_media'][0]['id'],mid)
                return json.dumps({'media':'sticker','media_id':mid,'direction':'funny'})
            return await old_chat(kind,system,user,max_tokens)
        self.api.chat=chat
        self.db.add_user(42,'смешно!',ts,10)
        self.assertTrue(await self.e.turn(42,self.db.pending(42,0)))
        media=[v for v in self.t.sent if v[0]=='media']
        self.assertEqual(media[0][2].content,'telegram-file')
        self.assertEqual(self.db.media_list(42)[0]['use_count'],1)
    async def test_cheap_failure_does_not_break_dialogue(self):
        self.api.fail_cheap=True; self.db.add_user(42,'привет',now_ts(),10)
        self.assertTrue(await self.e.turn(42,self.db.pending(42,0))); self.assertEqual([k for k,_ in self.api.calls],['cheap','main'])
    async def test_proactive_stops_after_unanswered_message(self):
        ts=now_ts(); mid=self.db.add_user(42,'hey',ts-20000,10); self.db.update(42,processed_id=mid,last_bot=ts-20000,next_proactive=ts-1)
        await self.e.tick(ts); self.assertEqual(len([k for k,_ in self.api.calls if k=='main']),1)
        p=self.db.profile(42); self.assertGreater(p['last_proactive'],p['last_user']); self.assertEqual(self.db.initiative_count(42,local_day(ts,p['timezone'])),1)
        self.db.update(42,next_proactive=ts-1); await self.e.tick(ts+30000)
        self.assertEqual(len([k for k,_ in self.api.calls if k=='main']),1)
    async def test_proactive_no_expensive_call_when_director_fails(self):
        self.api.fail_cheap=True; ts=now_ts(); mid=self.db.add_user(42,'hey',ts-20000,10); self.db.update(42,processed_id=mid,last_bot=ts-20000,next_proactive=ts-1)
        await self.e.tick(ts); self.assertEqual([k for k,_ in self.api.calls],['cheap'])
    async def test_summary_and_episode(self):
        for i in range(40): self.db.add_message(42,'user' if i%2==0 else 'assistant',f'message {i}',now_ts())
        await self.e.maybe_summary(42)
        self.assertEqual(self.db.profile(42)['summary'],'общий итог'); self.assertTrue(self.db.episode_search(42,'эпизод'))
    async def test_pause_message_updates_setting(self):
        self.db.add_user(42,'не пиши мне первым!',now_ts(),10)
        await self.e.turn(42,self.db.pending(42,0)); self.assertEqual(self.db.profile(42)['proactive'],0)


class StickerVision(unittest.IsolatedAsyncioTestCase):
    def message(self,sticker):
        return SimpleNamespace(text=None,caption=None,photo=None,document=None,sticker=sticker,animation=None,video=None,video_note=None,voice=None,audio=None)
    async def test_static_original_webp_without_thumbnail(self):
        buf=io.BytesIO(); Image.new('RGBA',(32,32),(255,0,0,180)).save(buf,format='WEBP')
        data=buf.getvalue(); calls=[]
        class Tr:
            async def download(self,file_id,size,max_bytes): calls.append(file_id); return data
        class API:
            async def describe(self,raw,mime,caption):
                calls.append((mime,raw[:8])); return 'Красный квадрат'
        cfg=config(vision=Endpoint('https://vision.test/v1','v','vision'))
        st=SimpleNamespace(emoji='❤️',is_animated=False,is_video=False,thumbnail=None,file_id='original-webp',file_size=len(data))
        answer=await observe(self.message(st),cfg,API(),Tr())
        self.assertEqual(calls,['original-webp',('image/png',b'\x89PNG\r\n\x1a\n')]); self.assertIn('оригинал статического стикера',answer); self.assertIn('Красный квадрат',answer)
    async def test_animated_with_thumbnail_and_without(self):
        buf=io.BytesIO(); Image.new('RGB',(32,32),'red').save(buf,format='JPEG'); data=buf.getvalue(); calls=[]
        class Tr:
            async def download(self,file_id,size,max_bytes): calls.append(file_id); return data
        class API:
            async def describe(self,raw,mime,caption): return 'Эскиз'
        cfg=config(vision=Endpoint('https://vision.test/v1','v','vision'))
        st=SimpleNamespace(emoji='😄',is_animated=True,is_video=False,thumbnail=None,file_id='tgs',file_size=10)
        answer=await observe(self.message(st),cfg,API(),Tr()); self.assertIn('отсутствует миниатюра',answer); self.assertEqual(calls,[])
        st.thumbnail=SimpleNamespace(file_id='thumb',file_size=len(data)); answer=await observe(self.message(st),cfg,API(),Tr()); self.assertIn('миниатюра анимированного',answer); self.assertEqual(calls,['thumb'])


class HTTPContracts(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_per_model(self):
        cfg=config(main_reasoning='high',cheap_reasoning='none',vision_reasoning='low',main_max_tokens=4096)
        db=Store(':memory:'); seen=[]
        def handler(req):
            seen.append(json.loads(req.content)); return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            api=Providers(cfg,db,client); await api.chat('main','s','u',1000); await api.chat('cheap','s','u',900)
        self.assertEqual(seen[0]['reasoning_effort'],'high'); self.assertEqual(seen[0]['max_tokens'],4096)
        self.assertEqual(seen[1]['reasoning_effort'],'none'); self.assertEqual(seen[1]['max_tokens'],900)
        db.close()
    async def test_default_client_construction(self):
        db=Store(':memory:')
        with patch.dict(os.environ,{'AI_TRUST_ENV_PROXY':'false'}):
            p=Providers(config(),db); await p.close()
        db.close()

    async def test_provider_routing_limits_media(self):
        cfg=config(main_daily=1,vision=Endpoint('https://vision.test/v1','v-key','vision'),image=Endpoint('https://image.test/v1','i-key','image'),embedding=Endpoint('https://embed.test/v1','e-key','embed'),speech=Endpoint('https://tts.test/v1','s-key','tts'),stt=Endpoint('https://stt.test/v1','t-key','stt'))
        db=Store(':memory:'); seen=[]
        def handler(req):
            seen.append((req.url.host,req.url.path,req.headers.get('authorization')))
            if req.url.path.endswith('/chat/completions'): return httpx.Response(200,json={'choices':[{'message':{'content':'test'}}]})
            if req.url.path.endswith('/embeddings'): return httpx.Response(200,json={'data':[{'embedding':[0.2,0.3]}]})
            if req.url.path.endswith('/images/generations'): return httpx.Response(200,json={'data':[{'url':'https://cdn.test/p.png'}]})
            if req.url.path.endswith('/audio/speech'): return httpx.Response(200,content=b'OggSsample')
            if req.url.path.endswith('/audio/transcriptions'): return httpx.Response(200,json={'text':'привет'})
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            api=Providers(cfg,db,client)
            self.assertEqual(await api.chat('main','system','user'),'test')
            with self.assertRaises(BudgetError): await api.chat('main','system','user')
            self.assertEqual(await api.chat('cheap','system','user'),'test')
            self.assertEqual(await api.describe(b'jpeg'),'test')
            self.assertEqual(await api.embed('query'),[0.2,0.3])
            self.assertEqual((await api.image('prompt')).kind,'photo')
            self.assertEqual((await api.speech('hi')).kind,'voice')
            self.assertEqual(await api.transcribe(b'ogg','voice.ogg'),'привет')
            self.assertIn(('vision.test','/v1/chat/completions','Bearer v-key'),seen)
        db.close()


if __name__=='__main__': unittest.main()
