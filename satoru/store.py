from pathlib import Path
import sqlite3, json, random
from .domain import State, terms, cosine


SCHEMA = '''
CREATE TABLE IF NOT EXISTS profiles (
 chat_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', timezone TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT '{}', summary TEXT NOT NULL DEFAULT '', summary_cursor INTEGER NOT NULL DEFAULT 0,
 last_user REAL NOT NULL DEFAULT 0, last_bot REAL NOT NULL DEFAULT 0, last_proactive REAL NOT NULL DEFAULT 0,
 next_proactive REAL NOT NULL DEFAULT 0, processed_id INTEGER NOT NULL DEFAULT 0,
 proactive INTEGER NOT NULL DEFAULT 1, voice INTEGER NOT NULL DEFAULT 0, media INTEGER NOT NULL DEFAULT 1,
 paused INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL REFERENCES profiles(chat_id) ON DELETE CASCADE,
 role TEXT NOT NULL CHECK(role IN ('user','assistant')), content TEXT NOT NULL, ts REAL NOT NULL, telegram_id INTEGER,
 UNIQUE(chat_id, telegram_id));
CREATE INDEX IF NOT EXISTS messages_chat_id ON messages(chat_id,id);
CREATE TABLE IF NOT EXISTS memories (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL REFERENCES profiles(chat_id) ON DELETE CASCADE,
 key TEXT NOT NULL, value TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, embedding TEXT, embedding_model TEXT,
 UNIQUE(chat_id,key));
CREATE INDEX IF NOT EXISTS memories_chat ON memories(chat_id,updated);
CREATE TABLE IF NOT EXISTS episodes (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL REFERENCES profiles(chat_id) ON DELETE CASCADE,
 start_id INTEGER NOT NULL, end_id INTEGER NOT NULL, text TEXT NOT NULL, ts REAL NOT NULL, embedding TEXT, embedding_model TEXT,
 UNIQUE(chat_id,end_id));
CREATE TABLE IF NOT EXISTS learned_media (
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL REFERENCES profiles(chat_id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('sticker','gif')), unique_id TEXT NOT NULL, file_id TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL,
 last_used REAL NOT NULL DEFAULT 0, use_count INTEGER NOT NULL DEFAULT 0,
 UNIQUE(chat_id,kind,unique_id));
CREATE INDEX IF NOT EXISTS learned_media_chat ON learned_media(chat_id,kind,updated);
CREATE TABLE IF NOT EXISTS usage (day TEXT NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(day,kind));
CREATE TABLE IF NOT EXISTS initiative_counts (chat_id INTEGER NOT NULL REFERENCES profiles(chat_id) ON DELETE CASCADE,
 day TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(chat_id,day));
'''


class Store:
    def __init__(self,path: Path | str):
        if str(path) != ':memory:': Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.conn=sqlite3.connect(str(path),timeout=10)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA synchronous=NORMAL')
        self.conn.executescript(SCHEMA)
        self.fts = False
        try:
            existed=bool(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_search'").fetchone())
            self.conn.executescript("""
            CREATE VIRTUAL TABLE IF NOT EXISTS message_search USING fts5(content,chat_id UNINDEXED,content='messages',content_rowid='id',tokenize='unicode61');
            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
              INSERT INTO message_search(rowid,content,chat_id) VALUES(new.id,new.content,new.chat_id);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
              INSERT INTO message_search(message_search,rowid,content,chat_id) VALUES('delete',old.id,old.content,old.chat_id);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
              INSERT INTO message_search(message_search,rowid,content,chat_id) VALUES('delete',old.id,old.content,old.chat_id);
              INSERT INTO message_search(rowid,content,chat_id) VALUES(new.id,new.content,new.chat_id);
            END;
            """)
            if not existed: self.conn.execute("INSERT INTO message_search(message_search) VALUES('rebuild')")
            self.conn.commit(); self.fts=True
        except sqlite3.OperationalError: pass

    def close(self): self.conn.close()

    def ensure(self,chat_id,name,tz,proactive,ts):
        with self.conn:
            self.conn.execute('INSERT OR IGNORE INTO profiles(chat_id,name,timezone,proactive,created) VALUES(?,?,?,?,?)',
                              (chat_id,name[:100],tz,int(proactive),ts))
        return self.profile(chat_id)

    def profile(self,chat_id):
        row=self.conn.execute('SELECT * FROM profiles WHERE chat_id=?',(chat_id,)).fetchone()
        return dict(row) if row else None

    def profiles(self):
        return [dict(r) for r in self.conn.execute('SELECT * FROM profiles')]

    def update(self,chat_id,**changes):
        allowed={'name','timezone','state','summary','summary_cursor','last_user','last_bot','last_proactive','next_proactive','processed_id','proactive','voice','media','paused'}
        if not changes or not changes.keys()<=allowed: raise ValueError('Invalid profile update')
        fields=', '.join(f'{k}=?' for k in changes)
        with self.conn: self.conn.execute(f'UPDATE profiles SET {fields} WHERE chat_id=?',(*changes.values(),chat_id))

    def add_message(self,chat_id,role,content,ts,telegram_id=None):
        with self.conn:
            cur=self.conn.execute('INSERT OR IGNORE INTO messages(chat_id,role,content,ts,telegram_id) VALUES(?,?,?,?,?)',
                                  (chat_id,role,content[:30000],ts,telegram_id))
            if not cur.rowcount: return None
            return cur.lastrowid

    def add_user(self,chat_id,content,ts,telegram_id):
        with self.conn:
            cur=self.conn.execute('INSERT OR IGNORE INTO messages(chat_id,role,content,ts,telegram_id) VALUES(?,?,?,?,?)',
                                  (chat_id,'user',content[:30000],ts,telegram_id))
            if not cur.rowcount: return None
            self.conn.execute('UPDATE profiles SET last_user=MAX(last_user,?), next_proactive=0 WHERE chat_id=?',(ts,chat_id))
            return cur.lastrowid

    def pending(self,chat_id,after,limit=25):
        return [dict(r) for r in self.conn.execute('SELECT * FROM messages WHERE chat_id=? AND role=\'user\' AND id>? ORDER BY id LIMIT ?', (chat_id,after,limit))]

    def recent(self,chat_id,limit=24,before=None):
        q='SELECT * FROM messages WHERE chat_id=?'
        params=[chat_id]
        if before is not None: q+=' AND id<?'; params.append(before)
        rows=self.conn.execute(q+' ORDER BY id DESC LIMIT ?',(*params,limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def archive_search(self,chat_id,query,before,limit=6):
        words=sorted(terms(query)-{'которы','когда','можешь','можно','прямо','почему','потому','привет','сейчас','очень','просто','давай','будешь','будет','этот','этого','чтобы','такой','такое','вроде','вообще','снова','сегодня','пожалуй'})
        if not words: return []
        if self.fts:
            try:
                fts_query=' OR '.join('"'+w+'"*' for w in words[:16])
                return [dict(r) for r in self.conn.execute('SELECT m.* FROM message_search JOIN messages m ON m.id=message_search.rowid WHERE message_search MATCH ? AND m.chat_id=? AND m.id<? ORDER BY bm25(message_search) LIMIT ?', (fts_query,chat_id,before,limit))]
            except sqlite3.OperationalError: pass
        # Portable lexical fallback if SQLite was compiled without FTS5.
        scored=[]
        for r in self.conn.execute('SELECT * FROM messages WHERE chat_id=? AND id<? ORDER BY id DESC LIMIT 5000',(chat_id,before)):
            score=len(set(words)&terms(r['content']))
            if score: scored.append((score,dict(r)))
        scored.sort(key=lambda p:p[0],reverse=True)
        return [r for _,r in scored[:limit]]

    def add_episode(self,chat_id,start_id,end_id,text,ts,vector=None,model=None):
        with self.conn:
            self.conn.execute('INSERT OR REPLACE INTO episodes(chat_id,start_id,end_id,text,ts,embedding,embedding_model) VALUES(?,?,?,?,?,?,?)',
                (chat_id,start_id,end_id,text[:2000],ts,json.dumps(vector) if vector else None,model if vector else None))

    def episode_search(self,chat_id,query,vector=None,model='',limit=5):
        words=terms(query); scored=[]
        for i,r in enumerate(self.conn.execute('SELECT * FROM episodes WHERE chat_id=? ORDER BY end_id DESC LIMIT 1000',(chat_id,))):
            match=len(words & terms(r['text']))/max(1,len(words)); sim=0
            if vector and r['embedding'] and r['embedding_model']==model:
                try: sim=max(0,cosine(vector,json.loads(r['embedding'])))
                except (ValueError,TypeError): pass
            if match or sim>0.35 or i<1: scored.append((match*0.65+sim*0.65+0.02/(i+1),r['text']))
        scored.sort(key=lambda p:p[0],reverse=True)
        return [text for _,text in scored[:limit]]

    def summary_batch(self,chat_id,cursor,keep,threshold):
        rows=self.conn.execute('SELECT * FROM messages WHERE chat_id=? AND id>? ORDER BY id LIMIT 300',(chat_id,cursor)).fetchall()
        if len(rows)<threshold+keep: return []
        return [dict(r) for r in rows[:-keep][:30]]

    def add_fact(self,chat_id,key,value,ts,embedding=None,embedding_model=None):
        with self.conn:
            existing=self.conn.execute('SELECT id,value FROM memories WHERE chat_id=? AND key=?',(chat_id,key)).fetchone()
            if existing and existing['value']==value and embedding is None:
                return existing['id']
            self.conn.execute('''INSERT INTO memories(chat_id,key,value,created,updated,embedding,embedding_model) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(chat_id,key) DO UPDATE SET value=excluded.value,updated=excluded.updated,embedding=excluded.embedding,embedding_model=excluded.embedding_model''',
                (chat_id,key[:80],value[:1000],ts,ts,json.dumps(embedding) if embedding else None,embedding_model if embedding else None))
            return self.conn.execute('SELECT id FROM memories WHERE chat_id=? AND key=?',(chat_id,key[:80])).fetchone()[0]

    def set_embedding(self,chat_id,mid,vector,model):
        with self.conn: self.conn.execute('UPDATE memories SET embedding=?,embedding_model=? WHERE chat_id=? AND id=?',(json.dumps(vector),model,chat_id,mid))

    def facts(self,chat_id,limit=1000,public=False):
        cols='id,key,value,updated' if public else '*'
        return [dict(r) for r in self.conn.execute(f'SELECT {cols} FROM memories WHERE chat_id=? ORDER BY updated DESC LIMIT ?',(chat_id,limit))]

    def search(self,chat_id,query,vector=None,model='',limit=8):
        tokens=terms(query); rows=self.facts(chat_id,1000)
        scored=[]
        for i,r in enumerate(rows):
            rterms=terms(r['key']+' '+r['value'])
            lexical=len(tokens & rterms)/max(1,len(tokens))
            semantic=0
            if vector and r['embedding'] and r['embedding_model']==model:
                try: semantic=max(0,cosine(vector,json.loads(r['embedding'])))
                except (ValueError,TypeError): pass
            relevance=lexical*0.65+semantic*0.65+0.04/(1+i)
            if lexical or semantic>0.35 or i<3: scored.append((relevance,r))
        scored.sort(key=lambda x:x[0],reverse=True)
        return [{'id':r['id'],'key':r['key'],'value':r['value']} for _,r in scored[:limit]]

    def learn_media(self,chat_id,kind,unique_id,file_id,description,tags,ts,limit=500):
        if kind not in ('sticker','gif') or not unique_id or not file_id: return None
        with self.conn:
            self.conn.execute("""INSERT INTO learned_media(chat_id,kind,unique_id,file_id,description,tags,created,updated) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(chat_id,kind,unique_id) DO UPDATE SET file_id=excluded.file_id,updated=excluded.updated,
                description=CASE
                WHEN instr(excluded.description,'[Наблюдение модели зрения')>0 AND (instr(learned_media.description,'[Наблюдение модели зрения')=0 OR instr(excluded.description,'[Источник зрения: оригинал статического стикера]')>0) THEN excluded.description
                WHEN instr(learned_media.description,'[Наблюдение модели зрения')>0 THEN learned_media.description
                WHEN length(excluded.description)>length(learned_media.description) THEN excluded.description ELSE learned_media.description END,
                tags=CASE WHEN length(excluded.tags)>length(learned_media.tags) THEN excluded.tags ELSE learned_media.tags END""",
                (chat_id,kind,unique_id,file_id,description[:1000],tags[:500],ts,ts))
            self.conn.execute('DELETE FROM learned_media WHERE chat_id=? AND id NOT IN (SELECT id FROM learned_media WHERE chat_id=? ORDER BY updated DESC,id DESC LIMIT ?)',(chat_id,chat_id,limit))
            row=self.conn.execute('SELECT id FROM learned_media WHERE chat_id=? AND kind=? AND unique_id=?',(chat_id,kind,unique_id)).fetchone()
            return row[0] if row else None

    def media_list(self,chat_id,limit=100,kind=None):
        sql='SELECT * FROM learned_media WHERE chat_id=?'; params=[chat_id]
        if kind: sql+=' AND kind=?'; params.append(kind)
        return [dict(r) for r in self.conn.execute(sql+' ORDER BY updated DESC,id DESC LIMIT ?',(*params,limit))]

    def media_count(self,chat_id):
        return {r['kind']:r['n'] for r in self.conn.execute('SELECT kind,count(*) n FROM learned_media WHERE chat_id=? GROUP BY kind',(chat_id,))}

    def media_candidates(self,chat_id,query,ts,cooldown=0,kind=None,limit=12):
        words=terms(query); scored=[]
        for r in self.media_list(chat_id,5000,kind):
            if r['last_used'] and ts-r['last_used']<cooldown: continue
            overlap=len(words & terms(r['description']+' '+r['tags']))
            # Prefer semantic labels/word overlap, then least recently sent. The director judges relevance.
            scored.append((overlap,-r['last_used'],r['updated'],r))
        scored.sort(key=lambda x:x[:3],reverse=True)
        return [r for *_,r in scored[:limit]]

    def media_used(self,chat_id,mid,ts):
        with self.conn: self.conn.execute('UPDATE learned_media SET last_used=?,use_count=use_count+1 WHERE chat_id=? AND id=?',(ts,chat_id,mid))

    def forget_media(self,chat_id,mid):
        with self.conn: return bool(self.conn.execute('DELETE FROM learned_media WHERE chat_id=? AND id=?',(chat_id,mid)).rowcount)

    def forget(self,chat_id,mid):
        with self.conn: return bool(self.conn.execute('DELETE FROM memories WHERE chat_id=? AND id=?',(chat_id,mid)).rowcount)

    def reset(self,chat_id):
        with self.conn: self.conn.execute('DELETE FROM profiles WHERE chat_id=?',(chat_id,))

    def export(self,chat_id):
        p=self.profile(chat_id)
        rows=[dict(r) for r in self.conn.execute('SELECT role,content,ts FROM messages WHERE chat_id=? ORDER BY id',(chat_id,))]
        return {'profile':p,'memories':self.facts(chat_id,100000,public=True),'episodes':[dict(r) for r in self.conn.execute('SELECT start_id,end_id,text,ts FROM episodes WHERE chat_id=? ORDER BY end_id',(chat_id,))],'messages':rows,'learned_media':self.media_list(chat_id,5000)}

    def claim(self,day,kind,cap):
        """Reserve a provider call before sending it; failed calls also count."""
        if cap<=0: return False
        with self.conn:
            self.conn.execute('INSERT OR IGNORE INTO usage(day,kind,count) VALUES(?,?,0)',(day,kind))
            cur=self.conn.execute('UPDATE usage SET count=count+1 WHERE day=? AND kind=? AND count<?',(day,kind,cap))
            return bool(cur.rowcount)

    def counts(self,day):
        return {r['kind']:r['count'] for r in self.conn.execute('SELECT kind,count FROM usage WHERE day=?',(day,))}

    def initiative_count(self,chat_id,day):
        row=self.conn.execute('SELECT count FROM initiative_counts WHERE chat_id=? AND day=?',(chat_id,day)).fetchone()
        return row[0] if row else 0

    def record_initiative(self,chat_id,day,ts,next_ts):
        with self.conn:
            self.conn.execute('INSERT INTO initiative_counts(chat_id,day,count) VALUES(?,?,1) ON CONFLICT(chat_id,day) DO UPDATE SET count=count+1',(chat_id,day))
            self.conn.execute('UPDATE profiles SET last_proactive=?,next_proactive=? WHERE chat_id=?',(ts,next_ts,chat_id))
