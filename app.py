import os
import uuid
import json  # [필수] 문단별 오디오 목록을 다루기 위해 추가
from flask import Flask, render_template, request, redirect, url_for, flash
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from gtts import gTTS
from pdf2image import convert_from_path
from mutagen.mp3 import MP3

app = Flask(__name__)
app.config['SECRET_KEY'] = 'my-secret-key-1234'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'

# --- 경로 설정 ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Poppler 경로 (사용자 폴더 구조에 맞춤)
POPPLER_PATH = os.path.join(BASE_DIR, 'poppler', 'poppler-25.12.0', 'Library', 'bin')

# 저장 폴더 설정
app.config['UPLOAD_FOLDER'] = os.path.join(BASE_DIR, 'static', 'uploads')
SLIDES_FOLDER = os.path.join(BASE_DIR, 'static', 'slides')
AUDIO_FOLDER = os.path.join(BASE_DIR, 'static', 'audio')

# 폴더가 없으면 생성
for path in [app.config['UPLOAD_FOLDER'], SLIDES_FOLDER, AUDIO_FOLDER]:
    os.makedirs(path, exist_ok=True)

# --- 데이터베이스 및 로그인 설정 ---
db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    password = db.Column(db.String(150), nullable=False)
    presentations = db.relationship('Presentation', backref='author', lazy=True)

class Presentation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(100), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    # 발표 삭제 시 슬라이드도 함께 삭제 (cascade)
    slides = db.relationship('Slide', backref='presentation', lazy=True, cascade="all, delete-orphan")

class Slide(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slide_number = db.Column(db.Integer, nullable=False)
    image_path = db.Column(db.String(200), nullable=False)
    script = db.Column(db.Text, nullable=True)
    # audio_path에는 이제 파일 경로 하나가 아니라, JSON 리스트 문자열이 들어갈 수 있음
    # 예: '["audio/1_0.mp3", "audio/1_1.mp3"]'
    audio_path = db.Column(db.String(500), nullable=True)
    duration = db.Column(db.Float, default=0.0)
    presentation_id = db.Column(db.Integer, db.ForeignKey('presentation.id'), nullable=False)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# --- 라우트 ---

@app.route('/')
def index():
    if current_user.is_authenticated:
        presentations = Presentation.query.filter_by(user_id=current_user.id).all()
        return render_template('upload.html', presentations=presentations)
    return redirect(url_for('login'))

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        username = request.form['username']
        password = generate_password_hash(request.form['password'], method='pbkdf2:sha256')
        try:
            new_user = User(username=username, password=password)
            db.session.add(new_user)
            db.session.commit()
            return redirect(url_for('login'))
        except:
            flash("이미 존재하는 아이디입니다.")
    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form['username']).first()
        if user and check_password_hash(user.password, request.form['password']):
            login_user(user)
            return redirect(url_for('index'))
        flash("아이디 또는 비밀번호가 틀렸습니다.")
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/upload', methods=['POST'])
@login_required
def upload_pdf():
    if 'pdf_file' not in request.files: return redirect(url_for('index'))
    file = request.files['pdf_file']
    title = request.form['title']
    
    if file and file.filename.endswith('.pdf'):
        filename = secure_filename(file.filename)
        pdf_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(pdf_path)
        
        new_presentation = Presentation(title=title, author=current_user)
        db.session.add(new_presentation)
        db.session.commit()
        
        try:
            images = convert_from_path(pdf_path, poppler_path=POPPLER_PATH)
        except Exception as e:
            return f"Poppler 오류: {e}"

        uid = str(uuid.uuid4())[:8]
        for i, img in enumerate(images):
            img_name = f"slide_{uid}_{i}.jpg"
            img.save(os.path.join(SLIDES_FOLDER, img_name), 'JPEG')
            
            slide = Slide(slide_number=i, image_path=f"slides/{img_name}", presentation_id=new_presentation.id)
            db.session.add(slide)
        
        db.session.commit()
        return redirect(url_for('editor', pid=new_presentation.id))
        
    return "PDF 파일만 업로드 가능합니다."

# --- [수정됨] 대본 저장 및 오디오 생성 로직 ---
@app.route('/editor/<int:pid>', methods=['GET', 'POST'])
@login_required
def editor(pid):
    presentation = Presentation.query.get_or_404(pid)
    if presentation.author != current_user: return "권한 없음"

    if request.method == 'POST':
        for slide in presentation.slides:
            full_text = request.form.get(f'script_{slide.id}')
            
            if full_text and full_text.strip():
                slide.script = full_text
                
                # 1. 텍스트를 줄바꿈 기준으로 쪼갭니다.
                lines = full_text.replace('\r\n', '\n').split('\n')
                
                audio_paths_list = [] # 생성된 파일 경로들을 담을 리스트
                
                # 2. 문단별로 각각 오디오 파일 생성
                for idx, line in enumerate(lines):
                    if not line.strip(): continue # 빈 줄은 무시
                    
                    tts = gTTS(text=line, lang='ko')
                    
                    # 파일명: audio_슬라이드ID_순서.mp3
                    audio_name = f"audio_{slide.id}_{idx}.mp3"
                    save_path = os.path.join(AUDIO_FOLDER, audio_name)
                    tts.save(save_path)
                    
                    # DB에는 'audio/파일명' 형태의 상대 경로 저장
                    audio_paths_list.append(f"audio/{audio_name}")
                
                # 3. 파일 목록 리스트를 JSON 문자열로 변환하여 저장
                # 예: '["audio/1_0.mp3", "audio/1_1.mp3"]'
                if audio_paths_list:
                    slide.audio_path = json.dumps(audio_paths_list)
                    slide.duration = len(audio_paths_list) * 5 # 단순 참고용 길이
                else:
                    slide.audio_path = None

        db.session.commit()
        return redirect(url_for('player', pid=pid))

    return render_template('editor.html', presentation=presentation)

# --- [수정됨] 플레이어 데이터 전달 로직 ---
@app.route('/player/<int:pid>')
@login_required
def player(pid):
    presentation = Presentation.query.get_or_404(pid)
    slides_data = []
    
    for s in presentation.slides:
        if s.audio_path:
            # DB에 저장된 값이 JSON 리스트인지, 옛날 방식의 단일 문자열인지 확인
            final_audio_value = ""
            try:
                # 1. JSON 리스트 파싱 시도
                paths = json.loads(s.audio_path)
                
                if isinstance(paths, list):
                    # 리스트라면 각각 url_for로 변환 후 다시 JSON 문자열로 포장
                    full_urls = [url_for('static', filename=p) for p in paths]
                    final_audio_value = json.dumps(full_urls)
                else:
                    # 리스트가 아니면(혹시 모를 예외) 단일 파일로 처리
                    final_audio_value = url_for('static', filename=s.audio_path)
            except:
                # 2. JSON 파싱 실패 시 (옛날 데이터) -> 그냥 단일 파일 URL로 처리
                final_audio_value = url_for('static', filename=s.audio_path)

            slides_data.append({
                'image': url_for('static', filename=s.image_path),
                'audio': final_audio_value, # JSON 문자열 형태의 리스트 OR 단일 URL
                'duration': s.duration
            })
            
    return render_template('player.html', presentation=presentation, slides_data=slides_data)

@app.route('/delete/<int:pid>', methods=['POST'])
@login_required
def delete_presentation(pid):
    presentation = Presentation.query.get_or_404(pid)
    
    if presentation.author != current_user:
        flash("삭제 권한이 없습니다.")
        return redirect(url_for('index'))

    # 파일 삭제 로직
    for slide in presentation.slides:
        try:
            if slide.image_path:
                file_path = os.path.join(BASE_DIR, 'static', slide.image_path)
                if os.path.exists(file_path): os.remove(file_path)
            
            # 오디오 삭제 (JSON 리스트일 수도 있고 단일 파일일 수도 있음)
            if slide.audio_path:
                try:
                    paths = json.loads(slide.audio_path)
                    if isinstance(paths, list):
                        for p in paths:
                            f_path = os.path.join(BASE_DIR, 'static', p)
                            if os.path.exists(f_path): os.remove(f_path)
                    else:
                        raise ValueError
                except:
                    # 단일 파일인 경우
                    f_path = os.path.join(BASE_DIR, 'static', slide.audio_path)
                    if os.path.exists(f_path): os.remove(f_path)
        except Exception:
            pass
        
        # 슬라이드 레코드 삭제
        db.session.delete(slide)

    db.session.delete(presentation)
    db.session.commit()
    
    flash("발표가 삭제되었습니다.")
    return redirect(url_for('index'))

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True)