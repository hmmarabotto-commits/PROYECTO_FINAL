import os, json, uuid, threading, queue, time, requests, re, shutil, logging, subprocess
from datetime import datetime, timedelta
from flask import Flask, render_template, request, jsonify, session, redirect, send_from_directory
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from yt_dlp import YoutubeDL
import telebot
from telebot import types
from dotenv import load_dotenv

# --- 1. CONFIGURACIÓN ---
load_dotenv()
base_dir = os.path.dirname(os.path.abspath(__file__))

root_almacen = os.path.join(base_dir, 'HM_ALMACEN')
video_dir = os.path.join(root_almacen, 'VIDEOS')
audio_dir = os.path.join(root_almacen, 'MUSICA')
profiles_dir = os.path.join(root_almacen, 'PERFILES')
templates_dir = os.path.join(base_dir, 'templates')
static_dir = os.path.join(base_dir, 'static')
ffmpeg_path = os.path.join(base_dir, 'ffmpeg.exe') 

users_file = os.path.join(base_dir, 'users.json')
meta_file = os.path.join(base_dir, 'metadata.json')
activity_file = os.path.join(base_dir, 'activity_log.json')
config_file = os.path.join(base_dir, 'config_bot.json')
subs_file = os.path.join(base_dir, 'subscriptions.json')
history_file = os.path.join(base_dir, 'download_history.json')
log_file = os.path.join(base_dir, 'sistema.log')

logging.basicConfig(filename=log_file, level=logging.INFO, format='%(asctime)s - %(message)s')
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN')
ADMIN_CHAT_ID = os.getenv('TELEGRAM_ADMIN_ID')

for d in [root_almacen, video_dir, audio_dir, templates_dir, profiles_dir, static_dir]:
    if not os.path.exists(d): os.makedirs(d)

if not os.path.exists(users_file):
    with open(users_file, 'w') as f:
        json.dump({"admin": {"pass": generate_password_hash("123"), "rol": "admin", "favs": [], "avatar": None}}, f)

for f in [meta_file, config_file, activity_file, subs_file, history_file]:
    if not os.path.exists(f): 
        default = [] if f in [activity_file, subs_file, history_file] else {}
        with open(f, 'w') as fi: json.dump(default, fi)

app = Flask(__name__, template_folder=templates_dir, static_folder=static_dir)
app.secret_key = os.getenv('FLASK_SECRET', 'hm_v83_1_fix')
app.permanent_session_lifetime = timedelta(days=7)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024

# --- 2. HELPERS ---
def load_json(file):
    try:
        with open(file, 'r') as f: return json.load(f)
    except: return [] if file in [subs_file, history_file, activity_file] else {}

def save_json(file, data):
    try:
        with open(file, 'w') as f: json.dump(data, f, indent=4)
    except: pass

def log_activity(user, action, detail):
    try:
        entries = load_json(activity_file)
        if not isinstance(entries, list): entries = []
        entries.append({"timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "user": user, "action": action, "detail": detail})
        save_json(activity_file, entries[-2000:])
    except: pass

def update_metadata(filename, thumb, duration, artist=None, owner='admin'):
    if not filename: return
    db = load_json(meta_file)
    if filename not in db: db[filename] = {}
    if thumb: db[filename]['thumb'] = thumb
    if duration: db[filename]['duration'] = duration
    if artist: db[filename]['artist'] = artist
    if 'owner' not in db[filename]: db[filename]['owner'] = owner
    save_json(meta_file, db)

def limpiar_nombre(nombre):
    if not nombre: return "archivo"
    return re.sub(r'[^\w\s\-\(\)\.]', '', nombre).strip()[:100]

def get_storage_stats():
    total, used, free = shutil.disk_usage(root_almacen)
    v, a = 0, 0
    for root, dirs, files in os.walk(root_almacen):
        for f in files:
            try:
                sz = os.path.getsize(os.path.join(root,f))
                if f.endswith(('.mp4','.mkv')): v+=sz
                elif f.endswith(('.mp3','.m4a')): a+=sz
            except: pass
    return {'total':total, 'used':used, 'free':free, 'video_bytes':v, 'audio_bytes':a, 'other_bytes':used-v-a}

def get_chat_id(): return load_json(config_file).get("last_chat_id")
def set_chat_id(cid): save_json(config_file, {"last_chat_id": cid})

def comprimir_video(input_path, output_path):
    try:
        cmd = [ffmpeg_path, '-y', '-i', input_path, '-vf', 'scale=-2:480', '-c:v', 'libx264', '-crf', '28', '-preset', 'fast', '-c:a', 'aac', '-b:a', '128k', output_path]
        if os.name == 'nt': subprocess.run(cmd, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else: subprocess.run(cmd, check=True)
        return True
    except: return False

# --- 3. WORKERS ---
download_queue = queue.Queue()
active_tasks = {}
telegram_pending_links = {}

def monitor_worker():
    while True:
        try:
            if (shutil.disk_usage(root_almacen)[2] // (2**30)) < 5:
                files = []
                for r,d,f in os.walk(video_dir):
                    for file in f:
                        fp = os.path.join(r,file)
                        files.append({'p':fp, 't':os.path.getctime(fp)})
                files.sort(key=lambda x:x['t'])
                for f in files:
                    try: os.remove(f['p'])
                    except: pass
                    if (shutil.disk_usage(root_almacen)[2] // (2**30)) >= 6: break
            
            subs = load_json(subs_file)
            hist = load_json(history_file)
            for s in subs:
                try:
                    with YoutubeDL({'quiet':True,'extract_flat':True,'playlist_end':1,'ignoreerrors':True}) as y:
                        inf = y.extract_info(s['url'], download=False)
                        if 'entries' in inf and inf['entries']:
                            vid = inf['entries'][0]
                            if vid['id'] not in hist:
                                t_id = str(uuid.uuid4())
                                active_tasks[t_id] = {'id':t_id, 'nombre':vid['title'], 'percent':'0', 'status':'Auto Cola', 'tipo':'video', 'url':f"https://www.youtube.com/watch?v={vid['id']}", 'user_origin':'AutoMonitor'}
                                download_queue.put(active_tasks[t_id])
                                hist.append(vid['id'])
                                save_json(history_file, hist)
                except: pass
        except: pass
        time.sleep(3600)

threading.Thread(target=monitor_worker, daemon=True).start()

def progress_hook(d):
    task_id = d.get('info_dict', {}).get('task_id_interno')
    if task_id and d['status'] == 'downloading':
        active_tasks[task_id].update({'percent': d.get('_percent_str','0%').replace('%','').strip(), 'speed': d.get('_speed_str',''), 'status': 'Descargando'})

def download_worker():
    while True:
        task = download_queue.get()
        if task is None: break
        t_id = task['id']
        try:
            active_tasks[t_id]['status'] = "Conectando..."
            tipo = task['tipo']
            user_origin = task.get('user_origin', 'admin')
            chat_id = task.get('chat_id')
            artist = "Varios"
            
            try:
                with YoutubeDL({'quiet':True,'extract_flat':True}) as y:
                    i = y.extract_info(task['url'], download=False)
                    if 'title' in i: task['nombre'] = i['title']
                    if 'uploader' in i: artist = limpiar_nombre(i['uploader'])
            except: pass

            today = datetime.now().strftime('%Y-%m-%d')
            base = video_dir if tipo == 'video' else audio_dir
            target = os.path.join(base, today, artist)
            if not os.path.exists(target): os.makedirs(target)

            fname = limpiar_nombre(task['nombre'])
            has_ffmpeg = os.path.exists(ffmpeg_path)
            opts = {
                'outtmpl': os.path.join(target, f'{fname}.%(ext)s'),
                'progress_hooks': [progress_hook],
                'nocheckcertificate': True, 'ignoreerrors': True, 'quiet': False, 'noplaylist': True,
                'ffmpeg_location': ffmpeg_path if has_ffmpeg else None,
                'merge_output_format': 'mp4'
            }
            if tipo=='audio': opts.update({'format':'bestaudio/best','postprocessors':[{'key':'FFmpegExtractAudio','preferredcodec':'mp3'}]}) if has_ffmpeg else opts.update({'format':'bestaudio[ext=m4a]'})
            else: opts.update({'format':'bestvideo+bestaudio/best'})

            with YoutubeDL(opts) as ydl:
                ydl.params['info_dict'] = {'task_id_interno': t_id}
                info = ydl.extract_info(task['url'], download=True)
                if 'entries' in info: info = info['entries'][0]
                final_f = os.path.basename(ydl.prepare_filename(info))
                if has_ffmpeg: final_f = os.path.splitext(final_f)[0] + ('.mp3' if tipo=='audio' else '.mp4')
                
                update_metadata(final_f, info.get('thumbnail'), info.get('duration_string'), artist, owner=user_origin)
                log_activity(user_origin, 'descarga', task['nombre'])
                
                if chat_id:
                    try:
                        bot = telebot.TeleBot(TELEGRAM_TOKEN)
                        full_path = os.path.join(target, final_f)
                        if os.path.getsize(full_path) < 49*1024*1024:
                            bot.send_message(chat_id, "⬆️ Subiendo...")
                            with open(full_path, 'rb') as f:
                                if tipo=='audio': bot.send_audio(chat_id, f, caption=task['nombre'])
                                else: bot.send_video(chat_id, f, caption=task['nombre'])
                        elif tipo == 'video':
                            bot.send_message(chat_id, "⚠️ Pesado. Comprimiendo...")
                            tmp = os.path.join(target, f"tg_{final_f}")
                            if comprimir_video(full_path, tmp) and os.path.getsize(tmp) < 49*1024*1024:
                                with open(tmp, 'rb') as f: bot.send_video(chat_id, f, caption=f"{task['nombre']} (Ligero)")
                                os.remove(tmp)
                            else: bot.send_message(chat_id, "❌ Muy pesado aun comprimido.")
                        else: bot.send_message(chat_id, "❌ Audio muy pesado.")
                    except: pass

            active_tasks[t_id].update({'percent':'100','status':'Completado','filename':final_f,'carpeta':'VIDEOS' if tipo=='video' else 'MUSICA','subcarpeta':f"{today}/{artist}"})
        except: active_tasks[t_id]['status'] = "Error"
        download_queue.task_done()

threading.Thread(target=download_worker, daemon=True).start()

# --- 4. TELEGRAM BOT ---
def start_bot():
    if not TELEGRAM_TOKEN: return
    bot = telebot.TeleBot(TELEGRAM_TOKEN)
    def es_admin(m): return not ADMIN_CHAT_ID or str(m.chat.id) == str(ADMIN_CHAT_ID)

    @bot.message_handler(commands=['start'])
    def w(m):
        if es_admin(m): set_chat_id(m.chat.id); bot.reply_to(m, "✅ HM System V83.1")

    @bot.message_handler(func=lambda m: True)
    def h(m):
        if not es_admin(m): return
        txt = m.text.strip()
        if re.search(r'http[s]?://', txt):
            rid = str(uuid.uuid4())[:8]; telegram_pending_links[rid] = txt
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🎬 Video", callback_data=f"video|{rid}"), types.InlineKeyboardButton("🎵 Audio", callback_data=f"audio|{rid}"))
            bot.reply_to(m, "🔗 Enlace detectado:", reply_markup=markup)
        else:
            msg = bot.reply_to(m, f"🔎 Buscando '{txt}'...")
            try:
                with YoutubeDL({'quiet':True,'noplaylist':True,'extract_flat':True}) as y:
                    i = y.extract_info(f"ytsearch1:{txt}", download=False)
                    if 'entries' in i and i['entries']:
                        v = i['entries'][0]; rid = str(uuid.uuid4())[:8]
                        telegram_pending_links[rid] = f"https://www.youtube.com/watch?v={v['id']}"
                        markup = types.InlineKeyboardMarkup()
                        markup.add(types.InlineKeyboardButton("🎬 Video", callback_data=f"video|{rid}"), types.InlineKeyboardButton("🎵 Audio", callback_data=f"audio|{rid}"))
                        bot.delete_message(m.chat.id, msg.message_id)
                        bot.send_message(m.chat.id, f"🎯 {v['title']}", reply_markup=markup)
                    else: bot.edit_message_text("❌ Sin resultados", m.chat.id, msg.message_id)
            except: bot.edit_message_text("❌ Error", m.chat.id, msg.message_id)

    @bot.callback_query_handler(func=lambda c: True)
    def cb(c):
        try:
            t, r = c.data.split('|'); u = telegram_pending_links.get(r)
            if not u: return
            del telegram_pending_links[r]; tid = str(uuid.uuid4())
            active_tasks[tid] = {'id':tid, 'nombre':'Procesando...', 'percent':'0', 'status':'Cola', 'tipo':t, 'url':u, 'user_origin':'Telegram', 'chat_id':c.message.chat.id}
            download_queue.put(active_tasks[tid])
            bot.edit_message_text(f"⏳ Descargando {t}...", c.message.chat.id, c.message.message_id)
        except: pass

    try: bot.infinity_polling()
    except: pass

threading.Thread(target=start_bot, daemon=True).start()

# --- 5. RUTAS WEB ---
@app.route('/manifest.json')
def manifest(): return send_from_directory(static_dir, 'manifest.json')
@app.route('/uploads/avatars/<filename>')
def avatar(filename): return send_from_directory(profiles_dir, filename)
@app.route('/')
def index():
    if not session.get('logged'): return redirect('/login')
    u = load_json(users_file).get(session.get('user'), {})
    return render_template('index.html', rol=session.get('rol'), user=session.get('user'), avatar=u.get('avatar'))
@app.route('/login', methods=['GET','POST'])
def login():
    if request.method=='POST':
        u=request.form.get('usuario');p=request.form.get('password');db=load_json(users_file)
        if u in db and check_password_hash(db[u]['pass'],p):
            session['logged']=True;session['user']=u;session['rol']=db[u]['rol']
            return redirect('/')
    return render_template('login.html')
@app.route('/logout')
def logout(): session.clear(); return redirect('/login')
@app.route('/api/estado')
def estado():
    if not session.get('logged'): return jsonify({})
    if session.get('rol') == 'admin': return jsonify(active_tasks)
    return jsonify({k:v for k,v in active_tasks.items() if v.get('user_origin') == session.get('user')})
@app.route('/galeria')
def galeria():
    if not session.get('logged'): return jsonify([])
    u = session.get('user'); r = session.get('rol'); c = []; m = load_json(meta_file)
    def s(b, t):
        if not os.path.exists(b): return
        for rt, ds, fs in os.walk(b):
            for f in fs:
                meta = m.get(f, {})
                if r != 'admin' and meta.get('owner','admin') != u: continue
                rel = os.path.relpath(rt, b).replace('\\','/')
                if rel=='.': rel=''
                c.append({'nombre':f, 'sub':rel, 'carpeta':'VIDEOS' if t=='VIDEO' else 'MUSICA', 'type':t, 'thumb':meta.get('thumb'), 'duration':meta.get('duration'), 'mtime':os.path.getmtime(os.path.join(rt,f))})
    s(video_dir, 'VIDEO'); s(audio_dir, 'AUDIO')
    return jsonify(c)
@app.route('/api/usuarios', methods=['GET','POST'])
def api_users():
    if session.get('rol')!='admin': return jsonify({'error':403})
    db=load_json(users_file)
    if request.method=='POST':
        d=request.json; u=d.get('user')
        if d['accion']=='crear' and u not in db: db[u]={'pass':generate_password_hash(d['pass']), 'rol':d['rol'], 'favs':[], 'avatar':None}
        elif d['accion']=='borrar' and u in db: del db[u]
        elif d['accion']=='editar' and u in db: db[u]['pass']=generate_password_hash(d['pass'])
        save_json(users_file, db)
        return jsonify({'status':'ok'})
    return jsonify([{'user':k,'rol':v['rol']} for k,v in db.items()])
@app.route('/api/storage_stats')
def st(): return jsonify(get_storage_stats())
@app.route('/api/dashboard_data')
def dash(): l=load_json(activity_file); return jsonify({'recent_logs':l[-20:][::-1] if isinstance(l,list) else [], 'tasks_count':len(active_tasks)})

@app.route('/api/encolar', methods=['POST'])
def enc(): 
    d=request.json; t=str(uuid.uuid4()); 
    active_tasks[t]={'id':t,'nombre':d['title'],'percent':'0','status':'Cola','tipo':d['tipo'],'url':d['url'],'user_origin':session.get('user')}; 
    download_queue.put(active_tasks[t]); 
    return jsonify({'status':'ok'})

@app.route('/api/limpiar', methods=['POST'])
def clr(): active_tasks.clear(); return jsonify({'status':'ok'})

@app.route('/api/eliminar', methods=['POST'])
def eli(): 
    d=request.json; 
    if d.get('from_queue') and d.get('force_id') in active_tasks: del active_tasks[d['force_id']]
    return jsonify({'status':'ok'})

@app.route('/api/sugerir')
def sug(): 
    try: return jsonify(requests.get(f"http://suggestqueries.google.com/complete/search?client=firefox&ds=yt&q={request.args.get('q','')}").json()[1]) 
    except: return jsonify([])

@app.route('/api/buscar', methods=['POST'])
def src():
    d=request.json; q=d.get('query','')
    try:
        if q.startswith('http'):
             with YoutubeDL({'quiet':True}) as y:
                i=y.extract_info(q,download=False)
                if 'entries' in i: i=i['entries'][0]
                return jsonify({'status':'ok','data':[{'title':i.get('title'),'duration':i.get('duration_string'),'thumb':i.get('thumbnail'),'url':q}]})
        else:
            with YoutubeDL({'quiet':True,'extract_flat':True}) as y:
                i=y.extract_info(f"ytsearch10:{q}",download=False)
                return jsonify({'status':'ok','data':[{'title':e['title'],'duration':'Info','thumb':f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg",'url':f"https://www.youtube.com/watch?v={e['id']}"} for e in i['entries']]})
    except: return jsonify({'status':'error'})

# --- BUSCADOR INTELIGENTE V84 ---
@app.route('/api/tendencias')
def tendencias():
    cat = request.args.get('cat', 'music')
    
    # 1. Configuración Regional (Prioridad Español/Latino)
    queries = {
        'music': 'ytsearch12:exitos musica latina mexico 2026',
        'gaming': 'ytsearch12:mejores momentos gaming español minecraft roblox gta',
        'viral': 'ytsearch12:videos virales mexico risa memes hoy'
    }
    
    query = queries.get(cat, queries['music'])

    # 2. Lógica de Aprendizaje ("Para Ti")
    if cat == 'parati':
        try:
            # Leemos el historial de actividad para ver qué te gusta
            logs = load_json(activity_file)
            last_download = None
            
            # Buscamos la última descarga realizada (de abajo hacia arriba)
            if isinstance(logs, list):
                for log in reversed(logs):
                    if log.get('action') == 'descarga':
                        last_download = log.get('detail') # Nombre del video
                        break
            
            if last_download:
                # Limpiamos el nombre para buscar cosas similares
                clean_name = re.sub(r'\.(mp4|mp3)', '', last_download)
                query = f"ytsearch12:{clean_name} mix similar"
            else:
                # Si es nuevo y no ha descargado nada, mostramos tendencias generales
                query = "ytsearch12:tendencias mexico hoy"
        except:
            query = "ytsearch12:tendencias mexico hoy"

    try:
        # Ejecutamos la búsqueda optimizada
        with YoutubeDL({'quiet':True, 'extract_flat':True, 'noplaylist':True}) as y:
            info = y.extract_info(query, download=False)
            data = []
            if 'entries' in info:
                for e in info['entries']:
                    data.append({
                        'title': e.get('title', 'Video'), 
                        'id': e['id'], 
                        'thumb': f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg", 
                        'url': f"https://www.youtube.com/watch?v={e['id']}"
                    })
            return jsonify({'status':'ok', 'data': data})
    except Exception as e:
        logging.error(f"Error Tendencias: {e}")
        return jsonify({'status':'error', 'data':[]})
    except Exception as e:
        print(f"Error Tendencias: {e}") # Para que veas el error en la consola si falla
        return jsonify({'status':'error', 'data':[]})

@app.route('/api/suscripciones', methods=['GET','POST'])
def subs():
    if session.get('rol')!='admin': return jsonify([])
    s=load_json(subs_file)
    if request.method=='POST':
        d=request.json; 
        if d['accion']=='add': s.append({'nombre':'Canal', 'url':d['url']})
        elif d['accion']=='del': s=[x for x in s if x['url']!=d['url']]
        save_json(subs_file, s)
        return jsonify({'status':'ok'})
    return jsonify(s)
@app.route('/api/subir_foto', methods=['POST'])
def upf(): f=request.files['file']; db=load_json(users_file); fn=secure_filename(f"{session.get('user')}_{int(time.time())}.jpg"); f.save(os.path.join(profiles_dir, fn)); db[session.get('user')]['avatar']=fn; save_json(users_file,db); return jsonify({'status':'ok'})
@app.route('/api/batch_action', methods=['POST'])
def batch(): return jsonify({'status':'ok'}) 
@app.route('/ver/<path:p>')
def ver(p): return send_from_directory(root_almacen, p)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8080)