# app.py (modificado para usar IA local via ia_adapter.py)
import os
import json
import base64
import requests
import psycopg  # psycopg v3
from datetime import datetime
from flask import Flask, request, jsonify, render_template, flash, redirect, url_for
from flask_cors import CORS
from io import BytesIO
from dotenv import load_dotenv
from shutil import copyfile, copy2
from pathlib import Path

# Agendador (opcional – se você já usa email_ausentes/main)
from apscheduler.schedulers.background import BackgroundScheduler
from pytz import timezone

# módulo de envio (se existir)
try:
    import email_ausentes
except Exception:
    email_ausentes = None

load_dotenv()

# (OBS: ainda deixei as variáveis Face++ no .env/arquivo por compatibilidade,
# mas o sistema abaixo NÃO as usa para busca caso IA local esteja ativa.)
API_KEY = os.getenv("API_KEY", "")
API_SECRET = os.getenv("API_SECRET", "")
FACESET_ID = os.getenv("FACESET_ID", "ChamadaAlunos")
ARQUIVO_MAPA = "alunos_tokens.json"

# DB
DB_CONFIG = {
    'host': os.getenv('DB_HOST', 'localhost'),
    'dbname': os.getenv('DB_NAME', 'presenca_alunos'),
    'user': os.getenv('DB_USER', 'postgres'),
    'password': os.getenv('DB_PASSWORD', '123456'),
    'port': int(os.getenv('DB_PORT', 5432))
}

# IA local (adapter)
from ia_adapter import post_to_ia, normalize_ia_response

IA_CONFIDENCE_THRESHOLD = float(os.getenv("IA_CONFIDENCE_THRESHOLD", 80.0))  # % (mapeado 0..100)

# Diretório de imagens conhecidas (usado pela sua IA DeepFace)
KNOWN_DIR = os.getenv("KNOWN_DIR", "imagens_conhecidas")

app = Flask(__name__)
CORS(app)
app.secret_key = os.getenv("FLASK_SECRET", "troque-esta-chave")

alunos_tokens = {}

# ---------------- Helpers ----------------
def salvar_tokens():
    with open(ARQUIVO_MAPA, "w", encoding="utf-8") as f:
        json.dump(alunos_tokens, f, ensure_ascii=False)


def carregar_tokens():
    global alunos_tokens
    if os.path.exists(ARQUIVO_MAPA):
        with open(ARQUIVO_MAPA, "r", encoding="utf-8") as f:
            alunos_tokens = json.load(f)
    else:
        alunos_tokens = {}


def get_db_connection():
    try:
        return psycopg.connect(**DB_CONFIG)
    except Exception as e:
        print(f"Erro ao conectar ao banco: {e}")
        return None


def init_database():
    conn = get_db_connection()
    if conn:
        try:
            with conn, conn.cursor() as cur:
                # alunos
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS alunos (
                        id SERIAL PRIMARY KEY,
                        nome VARCHAR(100) NOT NULL,
                        face_token VARCHAR(255) UNIQUE,
                        data_cadastro TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        email_responsavel TEXT
                    );
                """)
                cur.execute("ALTER TABLE alunos ADD COLUMN IF NOT EXISTS email_responsavel TEXT;")

                # presencas
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS presencas (
                        id SERIAL PRIMARY KEY,
                        aluno_id INTEGER REFERENCES alunos(id),
                        data_presenca DATE DEFAULT CURRENT_DATE,
                        horario_presenca TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        presente BOOLEAN DEFAULT TRUE,
                        confianca DECIMAL(5,2),
                        UNIQUE(aluno_id, data_presenca)
                    );
                """)
        except Exception as e:
            print(f"Erro ao criar/ajustar tabelas: {e}")
        finally:
            conn.close()


def registrar_presenca(nome_aluno, confianca):
    conn = get_db_connection()
    if conn:
        try:
            with conn, conn.cursor() as cur:
                # já tem hoje?
                cur.execute("""
                    SELECT p.id FROM presencas p
                    JOIN alunos a ON p.aluno_id = a.id
                    WHERE a.nome = %s AND p.data_presenca = CURRENT_DATE
                """, (nome_aluno,))
                row = cur.fetchone()
                if row:
                    cur.execute("DELETE FROM presencas WHERE id = %s", (row[0],))
                    return "apagada"
                # insere
                cur.execute("""
                    INSERT INTO presencas (aluno_id, presente, confianca)
                    SELECT id, TRUE, %s FROM alunos WHERE nome = %s
                """, (confianca, nome_aluno))
                return True
        except Exception as e:
            print(f"Erro ao registrar presença: {e}")
            return False
        finally:
            conn.close()


def request_json_safe(method, url, **kwargs):
    """Faz requisição e retorna JSON ou erro detalhado."""
    try:
        resp = requests.request(method, url, timeout=20, **kwargs)
        # Sempre tentamos decodificar JSON, mesmo em 4xx
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text[:500]}

        if resp.status_code != 200:
            return {
                "error": f"HTTP {resp.status_code}",
                "endpoint": url,
                "details": body
            }
        return body
    except requests.exceptions.RequestException as e:
        return {"error": "Falha de requisição", "endpoint": url, "detalhes": str(e)}


# ---------------- Rotas ----------------
@app.route('/')
def index():
    return render_template("index.html")


@app.route('/admin')
def admin_panel():
    conn = get_db_connection()
    if not conn:
        return "Erro de conexão com banco"
    try:
        with conn, conn.cursor() as cur:
            # lista
            cur.execute("""
                SELECT a.id, a.nome,
                       a.email_responsavel,
                       COALESCE(p.presente, FALSE) as presente,
                       p.horario_presenca,
                       p.confianca
                FROM alunos a
                LEFT JOIN presencas p ON a.id = p.aluno_id
                 AND p.data_presenca = CURRENT_DATE
                ORDER BY a.nome
            """)
            dados = cur.fetchall()

            # stats
            cur.execute("""
                SELECT COUNT(DISTINCT a.id) as total_alunos,
                       COUNT(CASE WHEN p.presente = TRUE THEN 1 END) as presentes_hoje
                FROM alunos a
                LEFT JOIN presencas p ON a.id = p.aluno_id
                 AND p.data_presenca = CURRENT_DATE
            """)
            stats = cur.fetchone()

        dados_formatados = []
        for row in dados:
            aluno_id, nome, email_resp, presente, horario, conf = row
            dados_formatados.append({
                'id': aluno_id,
                'nome': nome,
                'email_responsavel': email_resp,
                'presente': bool(presente),
                'horario': horario.strftime('%H:%M:%S') if horario else None,
                'confianca': float(conf) if conf is not None else None,
            })
        data_hoje = datetime.now().strftime('%d/%m/%Y')
        return render_template("admin.html",
                               dados=dados_formatados,
                               total_alunos=stats[0],
                               presentes_hoje=stats[1],
                               data_hoje=data_hoje)
    except Exception as e:
        return f"Erro: {e}"
    finally:
        conn.close()


@app.route('/alunos/<int:aluno_id>/email', methods=['POST'])
def atualizar_email_responsavel(aluno_id):
    novo_email = request.form.get("email_responsavel", "").strip()
    if not novo_email or "@" not in novo_email:
        flash("E-mail inválido.", "warning")
        return redirect(url_for("admin_panel"))
    conn = get_db_connection()
    if not conn:
        flash("Erro de conexão com banco.", "danger")
        return redirect(url_for("admin_panel"))
    try:
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE alunos SET email_responsavel = %s WHERE id = %s",
                        (novo_email, aluno_id))
        flash("E-mail do responsável atualizado.", "success")
    except Exception as e:
        flash(f"Erro ao atualizar e-mail: {e}", "danger")
    finally:
        conn.close()
    return redirect(url_for("admin_panel"))


@app.route('/admin/enviar_avisos')
def enviar_avisos():
    if not email_ausentes:
        flash("Módulo de e-mail não disponível.", "warning")
        return redirect(url_for("admin_panel"))
    try:
        enviados = email_ausentes.main()  # hoje
        if enviados:
            flash(f"Avisos enviados: {enviados}", "success")
        else:
            flash("Nenhum ausente hoje ou ninguém com e-mail cadastrado.", "info")
    except Exception as e:
        flash(f"Erro ao enviar avisos: {e}", "danger")
    return redirect(url_for("admin_panel"))


# ------------------ CADASTRO (modificado) ------------------
@app.route('/cadastrar_alunos', methods=['GET'])
def cadastrar_alunos():
    """
    Novo comportamento (IA local):
      - Lê a pasta 'alunos' com fotos nomeadas (nome.jpg)
      - Para cada foto: cria uma pasta em imagens_conhecidas/<nome>/ e copia a foto lá.
      - Insere o aluno no banco (se não existir) e registra um token local (nome_timestamp).
    """
    carregar_tokens()
    pasta = os.path.join(os.path.dirname(__file__), "alunos")
    if not os.path.exists(pasta):
        return jsonify({"status": "error", "message": "❌ Pasta 'alunos' não encontrada."}), 404

    arquivos = [f for f in os.listdir(pasta) if not f.startswith('.')]
    if not arquivos:
        return jsonify({"status": "warning", "message": "⚠️ Nenhuma foto encontrada na pasta 'alunos'."}), 200

    log_messages = []

    # Garante diretório conhecido pela IA
    os.makedirs(KNOWN_DIR, exist_ok=True)

    for foto in arquivos:
        nome = os.path.splitext(foto)[0]
        caminho = os.path.join(pasta, foto)

        # cria pasta imagens_conhecidas/<nome> e copia arquivo
        pasta_dest = os.path.join(KNOWN_DIR, nome)
        os.makedirs(pasta_dest, exist_ok=True)
        destino = os.path.join(pasta_dest, foto)
        try:
            copy2(caminho, destino)
        except Exception as e:
            log_messages.append(f"❌ Erro ao copiar {foto} para imagens_conhecidas: {e}")
            continue

        # registra no DB (se não existir)
        conn = get_db_connection()
        if conn:
            try:
                with conn, conn.cursor() as cur:
                    cur.execute("SELECT id FROM alunos WHERE nome = %s", (nome,))
                    existente = cur.fetchone()
                    if existente:
                        log_messages.append(f"⚠️ {nome} já está cadastrado.")
                    else:
                        # criamos um token local (nome + timestamp)
                        token_local = f"{nome}_{int(datetime.now().timestamp())}"
                        cur.execute("""
                            INSERT INTO alunos (nome, face_token)
                            VALUES (%s, %s)
                        """, (nome, token_local))
                        # salva no mapa local
                        alunos_tokens[token_local] = nome
                        log_messages.append(f"✅ {nome} cadastrado no banco e copiado para IA.")
            except Exception as e:
                log_messages.append(f"❌ Erro ao salvar aluno {nome}: {e}")
            finally:
                conn.close()

    salvar_tokens()
    return jsonify({"status": "success", "message": "Cadastro concluído (IA local).", "log": log_messages}), 200


# ------------------ CHAMADA (modificado) ------------------
@app.route('/chamada_webcam', methods=['POST'])
def chamada_webcam():
    """
    Recebe frame base64, envia para a IA local via ia_adapter.post_to_ia(),
    normaliza resposta e registra presença conforme confiança.
    """
    carregar_tokens()
    data = request.get_json(silent=True)

    if not data or "image_data" not in data:
        return jsonify({"status": "error", "message": "Nenhuma imagem recebida."}), 400

    try:
        # se data:image/png;base64,... cortar prefixo
        image_data_full = data.get('image_data')
        if ',' in image_data_full:
            image_data_base64 = image_data_full.split(',', 1)[1]
        else:
            image_data_base64 = image_data_full
    except Exception:
        return jsonify({"status": "error", "message": "Formato de imagem inválido."}), 400

    # Envia para a IA local (adapter)
    raw_ia = post_to_ia(image_data_base64)
    # Se post_to_ia já devolveu erro, propaga
    if raw_ia is None:
        return jsonify({"status": "error", "message": "Falha ao contatar IA local."}), 500
    if isinstance(raw_ia, dict) and raw_ia.get("error"):
        return jsonify({"status": "error", "message": f"IA: {raw_ia.get('error')}", "details": raw_ia}), 500

    # Normaliza
    norm = normalize_ia_response(raw_ia)
    if norm.get("status") == "error":
        return jsonify({"status": "error", "message": norm.get("message", "Erro IA"), "details": norm.get("raw")}), 500
    if norm.get("status") == "nao_detectado":
        return jsonify({"status": "nao_detectado", "message": norm.get("message", "Nenhum rosto detectado")}), 200

    nome = norm.get("nome", "Desconhecido")
    confidence = norm.get("confidence")
    if confidence is None:
        # se não houver confidence (caso raro), marcar como não identificado
        return jsonify({"status": "nao_identificado", "message": "Rosto detectado, sem confiança calculada."}), 200

    # Decide se é reconhecido com base no limiar (IA_CONFIDENCE_THRESHOLD)
    if confidence >= IA_CONFIDENCE_THRESHOLD:
        # Procuramos o nome na tabela alunos (nome exato)
        conn = get_db_connection()
        if not conn:
            return jsonify({"status": "error", "message": "Erro de conexão com banco."}), 500
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT id FROM alunos WHERE nome = %s", (nome,))
                row = cur.fetchone()
                if not row:
                    # Nome não encontrado na base -> tratar como não identificado
                    return jsonify({"status": "nao_identificado", "message": "Nome identificado pela IA mas não existe na base."}), 200

            resultado = registrar_presenca(nome, confidence)
            if resultado == "apagada":
                return jsonify({"status": "apagada", "nome": nome, "message": f"Presença de {nome} foi removida (toggle)."})
            elif resultado:
                return jsonify({"status": "presente", "nome": nome, "confidence": confidence})
            else:
                return jsonify({"status": "error", "message": "Erro ao registrar presença no banco."}), 500
        except Exception as e:
            return jsonify({"status": "error", "message": f"Erro ao verificar aluno: {e}"}), 500
        finally:
            conn.close()
    else:
        return jsonify({"status": "nao_identificado", "message": "Rosto detectado, mas sem confiança suficiente."}), 200


@app.route('/presencas')
def ver_presencas():
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Erro de conexão com banco"})
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""
                SELECT a.nome, p.data_presenca, p.horario_presenca, p.presente, p.confianca
                FROM presencas p
                JOIN alunos a ON p.aluno_id = a.id
                WHERE p.presente = TRUE
                ORDER BY p.data_presenca DESC, p.horario_presenca DESC
            """)
            presencas = cur.fetchall()
        presencas_list = []
        for p in presencas:
            presencas_list.append({
                'nome': p[0],
                'data': p[1].strftime('%d/%m/%Y'),
                'horario': p[2].strftime('%H:%M:%S'),
                'presente': p[3],
                'confianca': float(p[4]) if p[4] else 0
            })
        return jsonify({"presencas": presencas_list})
    except Exception as e:
        return jsonify({"error": f"Erro ao consultar presenças: {e}"}), 500
    finally:
        conn.close()


# -------------- Scheduler (opcional) --------------
def start_scheduler():
    if not email_ausentes:
        return
    tzname = os.getenv("TIMEZONE", "America/Sao_Paulo")
    tz = timezone(tzname)
    hour = int(os.getenv("EMAIL_SCHEDULE_HOUR", "18"))
    minute = int(os.getenv("EMAIL_SCHEDULE_MINUTE", "0"))
    sched = BackgroundScheduler(timezone=tz)
    sched.add_job(email_ausentes.main, "cron", hour=hour, minute=minute, id="avisos_diarios")
    sched.start()
    print(f"[SCHEDULER] Avisos diários agendados para {hour:02d}:{minute:02d} ({tzname})")


if __name__ == '__main__':
    init_database()
    # Garante estruturas
    if not os.path.exists("alunos"):
        os.makedirs("alunos")
    if not os.path.exists(KNOWN_DIR):
        os.makedirs(KNOWN_DIR)
    # start_scheduler()  # habilite se quiser

    print("🚀 Sistema iniciado! (IA local integrado)")
    print("- Interface: http://localhost:5000")
    print("- Admin: http://localhost:5000/admin")
    print("- API: http://localhost:5000/presencas")

    app.run(host='0.0.0.0', port=5000, debug=False)
