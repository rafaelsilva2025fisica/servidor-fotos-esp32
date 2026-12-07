from flask import Flask, jsonify, render_template_string, request, send_file, send_from_directory
from werkzeug.utils import secure_filename
from flask_sock import Sock
import threading
import time
import os
import base64
import uuid 
import textwrap 
import html   
import subprocess 
import json as json_volume
import imageio_ffmpeg
from datetime import datetime 
from openai import OpenAI
 
app = Flask(__name__)

# =========================================================
# GALERIA DE FOTOS
# =========================================================
PASTA_GALERIA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "galeria")
os.makedirs(PASTA_GALERIA, exist_ok=True)
sock = Sock(app)

# Galeria adicional de resoluções (independente da galeria de fotos).
PASTA_RESOLUCOES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "galeria_resolucoes")
os.makedirs(PASTA_RESOLUCOES, exist_ok=True)
resolucoes_jobs = {}
resolucoes_lock = threading.Lock()
resolucoes_semaforo = threading.Semaphore(1)  # evita vários lotes simultâneos
GERAR_RESOLUCOES_AUTOMATICAS = os.environ.get("GERAR_RESOLUCOES_AUTOMATICAS", "1") == "1"


# =========================================================
# CONFIGURAÇÃO
# =========================================================

AUDIO_DIR = "/tmp/audios" 
os.makedirs(AUDIO_DIR, exist_ok=True)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6-luna").strip()
OPENAI_TTS_MODEL = os.environ.get("OPENAI_TTS_MODEL", "gpt-4o-mini-tts").strip()
OPENAI_TTS_VOICE = os.environ.get("OPENAI_TTS_VOICE", "alloy").strip()
openai_client = OpenAI(api_key=OPENAI_API_KEY, timeout=90.0, max_retries=1) if OPENAI_API_KEY else None


# RLock evita deadlock quando uma rotina com lock chama outra que tambem usa lock.
lock = threading.RLock()

ARQUIVO_VOLUME = os.environ.get("ARQUIVO_VOLUME_AUDIO", os.path.join(os.path.dirname(os.path.abspath(__file__)), "volume_audio.json"))
volume_audio = 80
try:
    with open(ARQUIVO_VOLUME, encoding="utf-8") as f:
        v = json_volume.load(f)["volume"]
        if type(v) is int and 0 <= v <= 100:
            volume_audio = v
except (OSError, ValueError, KeyError, TypeError):
    pass

def filtro_volume_audio():
    with lock:
        return f"volume={volume_audio / 100:.2f}"

@app.route("/api/config-volume", methods=["GET", "POST"])
def configurar_volume_audio():
    global volume_audio
    with lock:
        if request.method == "POST":
            dados = request.get_json(silent=True)
            v = dados.get("volume") if isinstance(dados, dict) else None
            if type(v) is not int or not 0 <= v <= 100:
                return jsonify(erro="Volume deve ser inteiro de 0 a 100."), 400
            try:
                temporario = ARQUIVO_VOLUME + ".tmp"
                with open(temporario, "w", encoding="utf-8") as f:
                    json_volume.dump({"volume": v}, f)
                os.replace(temporario, ARQUIVO_VOLUME)
            except OSError:
                app.logger.exception("Falha ao salvar volume")
                return jsonify(erro="Não foi possível salvar a configuração."), 500
            volume_audio = v
        return jsonify(volume=volume_audio)


# Velocidade opcional das resoluções; sem ajuste, preserva a velocidade original de cada fluxo.
ARQUIVO_VELOCIDADE = os.environ.get("ARQUIVO_VELOCIDADE_AUDIO", os.path.join(os.path.dirname(os.path.abspath(__file__)), "velocidade_audio.json"))
velocidade_configurada = None

def velocidade_valida(v):
    return type(v) in (int, float) and 0.25 <= v <= 2.0

try:
    with open(ARQUIVO_VELOCIDADE, encoding="utf-8") as f:
        v = json_volume.load(f)["velocidade"]
        if velocidade_valida(v):
            velocidade_configurada = float(v)
except (OSError, ValueError, KeyError, TypeError):
    pass

def velocidade_efetiva(padrao):
    with lock:
        return padrao if velocidade_configurada is None else velocidade_configurada

@app.route("/api/config-velocidade", methods=["GET", "POST"])
def configurar_velocidade_audio():
    global velocidade_configurada
    with lock:
        if request.method == "POST":
            dados = request.get_json(silent=True)
            if not isinstance(dados, dict) or "velocidade" not in dados:
                return jsonify(erro="Configuração inválida."), 400
            v = dados["velocidade"]
            if v is not None and not velocidade_valida(v):
                return jsonify(erro="Velocidade deve estar entre 0,25 e 2,00."), 400
            try:
                temporario = ARQUIVO_VELOCIDADE + ".tmp"
                with open(temporario, "w", encoding="utf-8") as f:
                    json_volume.dump({"velocidade": v}, f)
                os.replace(temporario, ARQUIVO_VELOCIDADE)
            except OSError:
                app.logger.exception("Falha ao salvar velocidade")
                return jsonify(erro="Não foi possível salvar a configuração."), 500
            velocidade_configurada = v
        return jsonify(velocidade=velocidade_configurada)


ultimo_sinal_esp = 0.0
esp_ws = None
download_audio_atual = None
audios = {}
reset_geracao = 0  # invalida trabalhos de audio iniciados antes do reset
reset_pendente = False  # reenviar na proxima conexao da placa

# Arquivos enviados manualmente para /downloads no SD da ESP32
arquivos_sd = {}

# =========================================================
# SESSAO ATUAL DE EXERCICIOS
# =========================================================
exercicios_atuais = []
aguardando_resposta_menu = False
menu_audio_ativo = None
escolhas_recebidas = {}
foto_sessao_atual = None
nome_foto_sessao_atual = None
quantidade_exercicios_sessao = 0
gabarito_rapido_disponivel = False
texto_ultimo_gabarito = None
audios_exercicios_sessao = {}  # historico da foto
indice_audio_atual = 0  # 0 = menu inicial; -1 = gabarito; 1..N = exercicio
id_audio_atual = None

# Material-base opcional para a resolução dos exercícios do submenu.
# Também pode ser definido no Render por MATERIAL_BASE_FILE_ID.
material_base_file_id = os.environ.get("MATERIAL_BASE_FILE_ID", "").strip() or None
material_base_nome = "material configurado no Render" if material_base_file_id else None
MATERIAL_BASE_PREFIXO = "materialbase__"


logs_esp32 = []
MAX_LOGS_ESP32 = 20

# STATUS VISUAL DA IA
status_ia = {
    "estado": "AGUARDANDO",
    "titulo": "⚪ IA AGUARDANDO",
    "detalhe": "Aguardando uma nova foto ou uma escolha de exercício.",
    "inicio": time.time()
}

def atualizar_status_ia(estado, titulo, detalhe, esperado=None, expirar_menu=False):
    global status_ia, aguardando_resposta_menu

    with lock:
        if esperado is not None and (status_ia.get("estado"), status_ia.get("inicio")) != esperado:
            return False
        if expirar_menu:
            aguardando_resposta_menu = False
        estado_anterior = str(status_ia.get("estado", "AGUARDANDO")).upper().strip()

        status_ia = {
            "estado": estado,
            "titulo": titulo,
            "detalhe": detalhe,
            "inicio": time.time()
        }

        socket_atual = esp_ws

    estado_novo = str(estado).upper().strip()

    # O servidor é a fonte do estado LIVRE/OCUPADO.
    # Só avisa a ESP32 quando houver uma transição REAL:
    # qualquer estado ocupado -> AGUARDANDO.
    if estado_anterior != "AGUARDANDO" and estado_novo == "AGUARDANDO":
        if socket_atual is not None:
            try:
                socket_atual.send("SISTEMA_LIVRE")
                adicionar_log_esp32(
                    "OK",
                    "Servidor mudou de OCUPADO para LIVRE e avisou a ESP32."
                )
            except Exception as erro:
                print(
                    ">>> NAO FOI POSSIVEL ENVIAR SISTEMA_LIVRE:",
                    repr(erro),
                    flush=True
                )

    print(f"STATUS IA [{estado}] {titulo} - {detalhe}", flush=True)
    return True

def adicionar_log_esp32(nivel, mensagem):
    nivel = (nivel or "INFO").upper().strip()
    if nivel not in {"INFO", "OK", "AVISO", "ERRO"}:
        nivel = "INFO"

    item = {
        "id": uuid.uuid4().hex[:10],
        "hora": datetime.now().strftime("%d/%m %H:%M:%S"),
        "nivel": nivel,
        "mensagem": str(mensagem)[:500]
    }

    with lock:
        logs_esp32.append(item)
        if len(logs_esp32) > MAX_LOGS_ESP32:
            del logs_esp32[:-MAX_LOGS_ESP32]

    print(
        f"LOG ESP32 [{item['nivel']}] {item['mensagem']}",
        flush=True
    )

    return item



# =========================================================
# ESTADO DA ESP32
# =========================================================

def registrar_sinal_esp():
    global ultimo_sinal_esp

    with lock:
        ultimo_sinal_esp = time.time()


def segundos_desde_ultimo_sinal():
    with lock:
        ultimo = ultimo_sinal_esp

    if ultimo <= 0:
        return None

    return time.time() - ultimo


def esp_esta_online():
    with lock:
        return esp_ws is not None and ultimo_sinal_esp > 0 and time.time() - ultimo_sinal_esp < 30


# =========================================================
# PROTECAO: OPERACOES ABANDONADAS PELA ESP32
# Nao cancela processamento de IA; apenas espera por resposta da placa.
# =========================================================
ESTADOS_ESP_COM_TIMEOUT = {"REENVIANDO_AUDIO", "AGUARDANDO_AUDIO", "AGUARDANDO_REPRODUCAO", "AUDIO_ENVIADO", "AGUARDANDO_ESCOLHA", "BAIXANDO_AUDIO"}
ESTADOS_ERRO_COM_TIMEOUT = {"ERRO", "ERRO_AUDIO"}
TIMEOUT_ESTADO_ERRO = 30
TIMEOUT_ESTADO_ESP = 180  # segundos
TIMEOUT_MENU_ESP = 900  # download, reprodução e reconexão

def vigiar_estado_esp():
    global aguardando_resposta_menu
    while True:
        time.sleep(10)
        try:
            with lock:
                estado = str(status_ia.get("estado", "")).upper().strip()
                inicio = float(status_ia.get("inicio", time.time()))
                esperando_menu = aguardando_resposta_menu
            limite = (TIMEOUT_ESTADO_ERRO if estado in ESTADOS_ERRO_COM_TIMEOUT
                      else TIMEOUT_MENU_ESP if estado in ESTADOS_ESP_COM_TIMEOUT and esperando_menu
                      else TIMEOUT_ESTADO_ESP if estado in ESTADOS_ESP_COM_TIMEOUT else None)
            if limite is not None and time.time() - inicio > limite:
                if atualizar_status_ia("AGUARDANDO", "⚪ IA AGUARDANDO", "Operacao sem confirmacao ou erro anterior; sistema liberado.", esperado=(estado, inicio), expirar_menu=True):
                    adicionar_log_esp32("AVISO", f"Estado {estado} expirou apos {limite}s; liberando sistema.")
        except Exception as erro:
            print("ERRO NO VIGILANTE DE ESTADO:", repr(erro), flush=True)

threading.Thread(target=vigiar_estado_esp, daemon=True).start()

# =========================================================
# PÁGINA PRINCIPAL
# =========================================================

@app.route("/")
def pagina():
    return render_template_string("""
<!DOCTYPE html>
<html lang="pt-BR">

<head>

<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">

<title>Painel de controle</title>

<style>

* {
    box-sizing: border-box;
}

body {
    margin: 0;
    min-height: 100vh;
    background: #0d1117;
    color: #e6edf3;
    font-family: Arial, Helvetica, sans-serif;
    display: flex;
    justify-content: center;
    padding: 35px 18px;
}

.container {
    width: 100%;
    max-width: 720px;
}

.card {
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 16px;
    padding: 28px;
}

h1 {
    margin-top: 0;
    margin-bottom: 5px;
}

.subtitulo {
    color: #8b949e;
    margin-bottom: 25px;
}

.ia-status-card {
    background: #0d1117;
    border: 1px solid #30363d;
    border-radius: 12px;
    padding: 18px;
    margin-bottom: 18px;
}
.ia-status-topo { font-size: 13px; color: #8b949e; margin-bottom: 10px; font-weight: bold; }
#iaStatusTitulo { font-size: 20px; font-weight: bold; margin-bottom: 8px; }
#iaStatusDetalhe { color: #c9d1d9; line-height: 1.45; }
#iaStatusTempo { color: #8b949e; font-size: 13px; margin-top: 10px; }

.status-card {
    background: #0d1117;
    border: 1px solid #30363d;
    border-radius: 12px;
    padding: 22px;
    text-align: center;
    margin-bottom: 25px;
}

#espStatus {
    font-size: 24px;
    font-weight: bold;
}

.online {
    color: #3fb950;
}

.offline {
    color: #f85149;
}

.detalhe {
    color: #8b949e;
    margin-top: 8px;
    font-size: 14px;
}

.audio-card {
    background: #0d1117;
    border: 1px solid #30363d;
    border-radius: 12px;
    padding: 22px;
}

.botoes {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    margin-top: 15px;
}

button {
    border: 0;
    border-radius: 8px;
    padding: 13px 18px;
    font-size: 15px;
    font-weight: bold;
    cursor: pointer;
}

#gravar {
    background: #f85149;
    color: white;
}

#parar {
    background: #8b949e;
    color: white;
}

#enviar {
    background: #238636;
    color: white;
}

button:disabled {
    opacity: 0.45;
    cursor: not-allowed;
}

audio {
    width: 100%;
    margin-top: 20px;
}

#mensagem {
    margin-top: 20px;
    padding: 15px;
    border-radius: 8px;
    background: #161b22;
    min-height: 52px;
    line-height: 1.4;
}


.camera-actions {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
    margin-bottom: 18px;
}

.camera-actions button {
    width: 100%;
    padding: 12px 8px;
    font-size: 13px;
}

.camera-actions > div {
    grid-column: 1 / -1;
}

#tirarFoto {
    background: #1f6feb;
    color: white;
}

#galeria {
    background: #8957e5;
    color: white;
}

#resetLimpo {
    background: #da3633;
    color: white;
}

#uploadEsp {
    background: #238636;
    color: white;
}

#uploadMaterialBase {
    background: #1f6feb;
    color: white;
}

#mensagemCamera {
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 8px;
    padding: 12px;
    color: #8b949e;
    font-size: 13px;
    line-height: 1.4;
}

@media (max-width: 420px) {
    .camera-actions {
        grid-template-columns: 1fr;
    }
}


.galeria-modal {
    display: none;
    position: fixed;
    inset: 0;
    z-index: 1000;
    background: rgba(0,0,0,.88);
    overflow-y: auto;
    padding: 28px;
}

.galeria-modal.aberta {
    display: block;
}

.galeria-caixa {
    max-width: 1100px;
    margin: 0 auto;
    background: #0d1117;
    border: 1px solid #30363d;
    border-radius: 12px;
    padding: 20px;
}

.galeria-topo {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    margin-bottom: 18px;
}

.galeria-topo h2 {
    margin: 0;
}

#fecharGaleria {
    width: auto;
    background: #30363d;
    color: white;
}

.galeria-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 16px;
}

.foto-card {
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 10px;
    overflow: hidden;
}

.foto-card img {
    display: block;
    width: 100%;
    aspect-ratio: 4 / 3;
    object-fit: cover;
    cursor: pointer;
}

.foto-info {
    padding: 10px;
    font-size: 12px;
    color: #8b949e;
    overflow-wrap: anywhere;
}

.galeria-vazia {
    color: #8b949e;
    padding: 30px 0;
    text-align: center;
}


/* =========================================================
   LOGS ESP32 - painel independente à esquerda
   ========================================================= */
.logs-panel {
    position: fixed;
    left: 24px;
    top: 35px;
    width: 300px;
    max-height: calc(100vh - 70px);
    background: #161b22;
    border: 1px solid #30363d;
    border-radius: 14px;
    padding: 16px;
    z-index: 20;
    display: flex;
    flex-direction: column;
    gap: 12px;
}

.logs-topo {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
}

.logs-topo h2 {
    margin: 0;
    font-size: 18px;
}

#atualizarLogs,
#copiarLogs {
    padding: 8px 10px;
    font-size: 12px;
    background: #30363d;
    color: white;
}

#copiarLogs {
    background: #238636;
}

.logs-filtros {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
}

.logs-filtros button {
    padding: 7px 9px;
    font-size: 11px;
    background: #21262d;
    color: #c9d1d9;
}

.logs-filtros button.ativo {
    outline: 2px solid #58a6ff;
}

#limparLogs {
    background: #6e2b2b;
}

.logs-lista {
    overflow-y: auto;
    min-height: 220px;
    max-height: calc(100vh - 215px);
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding-right: 3px;
}

.log-item {
    border: 1px solid #30363d;
    border-radius: 8px;
    padding: 9px;
    background: #0d1117;
    font-size: 12px;
    line-height: 1.35;
}

.log-cabecalho {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 4px;
}

.log-hora {
    color: #8b949e;
}

.log-nivel {
    font-weight: bold;
}

.log-OK .log-nivel { color: #3fb950; }
.log-INFO .log-nivel { color: #58a6ff; }
.log-AVISO .log-nivel { color: #d29922; }
.log-ERRO .log-nivel { color: #f85149; }

.log-msg {
    color: #c9d1d9;
    overflow-wrap: anywhere;
}

.logs-vazio {
    color: #8b949e;
    text-align: center;
    padding: 24px 5px;
}

@media (max-width: 1400px) {
    .logs-panel {
        width: 250px;
    }
}

@media (max-width: 1150px) {
    .logs-panel {
        position: static;
        width: 100%;
        max-height: none;
        margin-bottom: 18px;
    }

    .logs-lista {
        max-height: 320px;
    }
}

/* GALERIA DE MATERIAIS */
.material-card {
    background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 14px;
}
.material-card.ativo { outline: 2px solid #3fb950; }
.material-nome { font-weight: bold; overflow-wrap: anywhere; margin-bottom: 8px; }
.material-status { color: #8b949e; font-size: 12px; margin-bottom: 10px; }
.material-acoes { display:flex; flex-wrap:wrap; gap:8px; }
.material-acoes button { padding:9px 11px; font-size:12px; }
.usar-material { background:#238636; color:white; }
.excluir-material { background:#da3633; color:white; }
#desativarMaterial { background:#8b949e; color:white; }
#novoMaterialGaleria { background:#1f6feb; color:white; }

/* GALERIA DE ÁUDIOS */
#audiosGaleria { background:#d29922; color:white; }
.audio-galeria-card {
    background:#161b22; border:1px solid #30363d; border-radius:10px; padding:14px;
}
.audio-galeria-titulo { font-weight:bold; margin-bottom:6px; overflow-wrap:anywhere; }
.audio-galeria-info { color:#8b949e; font-size:12px; margin-bottom:10px; }
.audio-galeria-card audio { width:100%; margin:8px 0 12px; }
.audio-galeria-acoes { display:flex; gap:8px; flex-wrap:wrap; }
.audio-galeria-acoes button { padding:9px 11px; font-size:12px; }
.excluir-audio { background:#da3633; color:white; }
#apagarTodosAudios { background:#da3633; color:white; }

</style>

</head>

<body>

<div class="logs-panel">
    <div class="logs-topo">
        <h2>📋 LOGS ESP32</h2>
        <div style="display:flex; gap:6px;">
            <button id="copiarLogs">📋 COPIAR</button>
            <button id="atualizarLogs">↻ ATUALIZAR</button>
        </div>
    </div>

    <div class="logs-filtros">
        <button class="filtro-log ativo" data-nivel="TODOS">TODOS</button>
        <button class="filtro-log" data-nivel="ERRO">ERROS</button>
        <button class="filtro-log" data-nivel="AVISO">AVISOS</button>
        <button class="filtro-log" data-nivel="OK">OK</button>
        <button class="filtro-log" data-nivel="INFO">INFO</button>
        <button id="limparLogs">LIMPAR</button>
    </div>

    <div id="logsLista" class="logs-lista">
        <div class="logs-vazio">Aguardando logs da ESP32...</div>
    </div>
</div>


<div class="container">

    <div class="card">

        <div class="camera-actions">
            <button id="tirarFoto">
                📷 TIRAR FOTO
            </button>

            <input id="fotoManualInput" type="file" accept="image/*" style="display:none;">
            <button id="enviarFotoIA" style="background:#238636;color:white;">
                📤 ENVIAR FOTO PARA IA
            </button>

            <button id="galeria">
                🖼️ GALERIA
            </button>
            <button id="abrirResolucoes" style="background:#0e7490;color:white;">📐 GALERIA DE RESOLUÇÕES</button>

            <button id="resetLimpo">
                🧹 RESET LIMPO
            </button>

            <input id="arquivoEsp" type="file" style="display:none;">
            <button id="uploadEsp">
                📁 UPLOAD PARA ESP32
            </button>



            <input id="materialBaseInput" type="file" accept=".pdf,.txt,.md,.doc,.docx" style="display:none;">
            <button id="uploadMaterialBase">
                📚 GALERIA DE MATERIAIS
            </button>


            <button id="audiosGaleria">
                🔊 GALERIA DE ÁUDIOS
            </button>

            <div id="mensagemCamera" hidden style="display:none;"></div>
            <div id="mensagemUploadEsp" hidden style="display:none;"></div>
            <div id="mensagemMaterialBase" hidden style="display:none;"></div>
        </div>

        <div class="ia-status-card">
            <div class="ia-status-topo">🤖 STATUS DA IA</div>
            <div id="sistemaOcupacao" style="font-size:18px; font-weight:bold; margin-bottom:10px;">🟢 SISTEMA LIVRE</div>
            <div id="iaStatusTitulo">⚪ IA AGUARDANDO</div>
            <div id="iaStatusDetalhe">Aguardando uma nova foto ou uma escolha de exercício.</div>
            <div id="iaStatusTempo">Neste estado há 0 s</div>
        </div>

        <div class="status-card">

            <div id="espStatus" class="offline">
                🔴 ESP32 DESCONECTADA
            </div>

            <div class="detalhe" id="espDetalhe">
                Aguardando ESP32...
            </div>

        </div>

        <div class="status-card" style="text-align:left;" id="painelDownloadAudio">
            <h2 style="margin:0 0 12px;font-size:18px;">⬇️ DOWNLOAD DE ÁUDIO — ESP32</h2>
            <div id="downloadAudioEstado" role="status">Aguardando download...</div>
            <progress id="downloadAudioBarra" max="100" value="0" style="width:100%;height:22px;accent-color:#58a6ff;margin:10px 0;"></progress>
            <strong id="downloadAudioPercentual">0%</strong>
            <div id="downloadAudioDetalhe" class="detalhe">Nenhum download monitorado.</div>
            <div class="detalhe">Estimativa dos blocos HTTP atendidos; conclusão confirmada pela ESP32.</div>
        </div>
        <script>
        async function atualizarDownloadAudio() {
            if (atualizarDownloadAudio.emCurso) return;
    atualizarDownloadAudio.emCurso = true;
    try {
                const r = await fetch("/api/progresso-download-audio", {cache: "no-store", signal: AbortSignal.timeout(15000)});
                if (!r.ok) throw new Error("Falha na consulta");
                const d = await r.json();
                const estados = {aguardando:"Aguardando download...", baixando:"Baixando áudio...", confirmando:"100% solicitado — aguardando confirmação da ESP32", confirmado:"Áudio recebido — confirmado pela ESP32", interrompido:"Transferência sem avanço ou com falha — aguardando retomada"};
                document.getElementById("downloadAudioEstado").textContent = estados[d.estado] || d.estado;
                document.getElementById("downloadAudioBarra").value = d.porcentagem || 0;
                document.getElementById("downloadAudioPercentual").textContent = (d.porcentagem || 0) + "%";
                document.getElementById("downloadAudioDetalhe").textContent = d.total ?
                    (d.bytes / 1048576).toFixed(2) + " / " + (d.total / 1048576).toFixed(2) + " MiB | " +
                    (d.velocidade / 1024).toFixed(1) + " KiB/s (estimativa) | " + d.segundos + " s | Retomadas: " + d.retomadas : "Nenhum download monitorado.";
            } catch(e) { document.getElementById("downloadAudioEstado").textContent = "Não foi possível consultar o progresso."; }
    finally { atualizarDownloadAudio.emCurso = false; }
        }
        atualizarDownloadAudio();
        setInterval(atualizarDownloadAudio, 1000);
        </script>

        <div class="status-card" id="painelVolumeIA" style="text-align:left;border:2px solid #58a6ff;background:#161b22;">
            <h2 style="margin-top:0;font-size:18px;">🔊 CONTROLE DE VOLUME GERAL</h2>
            <label for="volumeGeracao">Volume: <strong id="volumeGeracaoValor">—</strong></label>
            <input id="volumeGeracao" type="range" min="0" max="100" step="1" value="80" disabled style="width:100%;margin:15px 0;accent-color:#58a6ff;height:26px;">
            <button id="salvarVolumeGeracao" disabled style="background:#238636;color:white;width:100%;">SALVAR VOLUME</button>
            <div id="volumeGeracaoStatus" class="detalhe" role="status">Carregando configuração...</div>
            <p style="font-size:13px;color:#c9d1d9;margin-bottom:0;">Aplica-se a todos os novos áudios gerados: menus, resoluções, gabaritos, treinador e gravações do painel. 0% = mudo; 100% = volume original.</p>
        </div>
        <script>
const volumeGeracao = document.getElementById("volumeGeracao");
const volumeGeracaoValor = document.getElementById("volumeGeracaoValor");
const salvarVolumeGeracao = document.getElementById("salvarVolumeGeracao");
const volumeGeracaoStatus = document.getElementById("volumeGeracaoStatus");
volumeGeracao.oninput = () => { volumeGeracaoValor.textContent = volumeGeracao.value + "%"; volumeGeracaoStatus.textContent = "Alteração ainda não salva."; };
async function carregarVolumeGeracao() {
    try {
        const r = await fetch("/api/config-volume", {cache:"no-store"});
        if (!r.ok) throw new Error("Falha ao consultar volume");
        const d = await r.json();
        volumeGeracao.value = d.volume;
        volumeGeracaoValor.textContent = d.volume + "%";
        volumeGeracaoStatus.textContent = "Volume salvo: " + d.volume + "%. Aplica-se aos novos áudios.";
        volumeGeracao.disabled = salvarVolumeGeracao.disabled = false;
    } catch(e) { volumeGeracaoStatus.textContent = e.message; }
}
salvarVolumeGeracao.onclick = async () => {
    volumeGeracao.disabled = salvarVolumeGeracao.disabled = true;
    try {
        const r = await fetch("/api/config-volume", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({volume:Number(volumeGeracao.value)})});
        const d = await r.json();
        if (!r.ok) throw new Error(d.erro || "Falha ao salvar");
        volumeGeracaoStatus.textContent = "Volume salvo: " + d.volume + "%. Aplica-se aos novos áudios.";
    } catch(e) { volumeGeracaoStatus.textContent = e.message; }
    finally { volumeGeracao.disabled = salvarVolumeGeracao.disabled = false; }
};
carregarVolumeGeracao();
        </script>

        <div class="status-card" id="painelVelocidadeIA" style="text-align:left;border:2px solid #58a6ff;background:#161b22;">
            <h2 style="margin-top:0;font-size:18px;">⏩ VELOCIDADE DAS RESOLUÇÕES DA IA</h2>
            <label for="velocidadeGeracao">Velocidade: <strong id="velocidadeGeracaoValor">—</strong></label>
            <input id="velocidadeGeracao" type="range" min="0.25" max="2" step="0.05" value="0.55" disabled style="width:100%;margin:15px 0;accent-color:#58a6ff;height:26px;">
            <button id="salvarVelocidade" disabled style="background:#238636;color:white;width:100%;">SALVAR VELOCIDADE</button>
            <button id="restaurarVelocidade" disabled style="background:#30363d;color:white;width:100%;margin-top:8px;">RESTAURAR PADRÃO (0,55x)</button>
            <div id="velocidadeStatus" class="detalhe" role="status">Carregando configuração...</div>
            <p style="font-size:13px;color:#c9d1d9;margin-bottom:0;">Aplica-se somente às novas narrações de resoluções. Menus e gabaritos mantêm a velocidade original.</p>
        </div>
        <script>
        (() => {
            const slider = document.getElementById("velocidadeGeracao"), valor = document.getElementById("velocidadeGeracaoValor"), salvar = document.getElementById("salvarVelocidade"), restaurar = document.getElementById("restaurarVelocidade"), status = document.getElementById("velocidadeStatus");
            const formato = v => Number(v).toFixed(2).replace(".", ",") + "x";
            function mostrar(d) {
                slider.value = d.velocidade ?? 0.55;
                valor.textContent = d.velocidade === null ? formato(0.55) : formato(d.velocidade);
                status.textContent = d.velocidade === null ? "Velocidade padrão das resoluções: 0,55x." : "Velocidade salva: " + formato(d.velocidade);
            }
            function bloquear(v) { slider.disabled = salvar.disabled = restaurar.disabled = v; }
            slider.oninput = () => { valor.textContent = formato(slider.value); status.textContent = "Alteração ainda não salva."; };
            async function gravar(v) {
                bloquear(true);
                try {
                    const r = await fetch("/api/config-velocidade", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({velocidade:v})});
                    const d = await r.json(); if (!r.ok) throw new Error(d.erro || "Falha ao salvar"); mostrar(d);
                } catch(e) { status.textContent = e.message; } finally { bloquear(false); }
            }
            salvar.onclick = () => gravar(Number(slider.value));
            restaurar.onclick = () => gravar(null);
            (async () => { try { const r = await fetch("/api/config-velocidade", {cache:"no-store"}); if (!r.ok) throw new Error("Falha ao consultar velocidade"); mostrar(await r.json()); bloquear(false); } catch(e) { status.textContent = e.message; } })();
        })();
        </script>

        <div class="audio-card">

            <h2>🎙️ Enviar áudio</h2>

            <div class="botoes">

                <button id="gravar">
                    🎙️ GRAVAR
                </button>

                <button id="parar" disabled>
                    ⏹️ PARAR
                </button>

                <button id="enviar" disabled>
                    📤 ENVIAR PARA ESP32
                </button>

            </div>

            <audio id="player" controls></audio>

            <div id="mensagem">
                Grave um áudio para começar.
            </div>

        </div>

        <p style="margin:24px 0 0;text-align:center;font-size:13px;"><a href="/treinador" style="color:#8b949e;">🧪 Laboratório de treinamento da IA</a></p>

    </div>




</div>



<div id="galeriaModal" class="galeria-modal">
    <div class="galeria-caixa">
        <div class="galeria-topo">
            <h2>🖼️ Galeria</h2>
            <button id="fecharGaleria">FECHAR</button>
        </div>
        <div id="galeriaGrid" class="galeria-grid"></div>
    </div>
</div>

<div id="resolucoesModal" class="galeria-modal">
    <div class="galeria-caixa">
        <div class="galeria-topo"><h2>📐 Resoluções automáticas</h2>
            <button id="voltarGaleriaFotos" style="display:none;background:#30363d;color:white;">← VOLTAR PARA GALERIA</button>
            <button id="fecharResolucoes" style="background:#30363d;color:white;">FECHAR</button></div>
        <div id="resolucoesEstado" style="color:#8b949e;margin-bottom:14px;"></div>
        <div id="resolucoesGrid" class="galeria-grid"></div>
    </div>
</div>

<div id="visualizarResolucaoModal" class="galeria-modal" style="z-index:1001;">
    <div class="galeria-caixa">
        <div class="galeria-topo" style="position:sticky;top:0;background:#0d1117;padding:10px 0;z-index:1;"><h2 id="tituloVisualizarResolucao">Resolução</h2>
            <button id="voltarResolucoes" style="background:#30363d;color:white;">← VOLTAR PARA RESOLUÇÕES</button></div>
        <img id="imagemVisualizarResolucao" alt="Resolução" style="display:block;width:100%;height:auto;background:white;">
    </div>
</div>

<div id="materiaisModal" class="galeria-modal">
    <div class="galeria-caixa">
        <div class="galeria-topo">
            <h2>📚 Galeria de Materiais</h2>
            <button id="fecharMateriais">FECHAR</button>
        </div>
        <div class="botoes" style="margin-top:0; margin-bottom:18px;">
            <button id="novoMaterialGaleria">+ ADICIONAR MATERIAL</button>
            <button id="desativarMaterial">DESATIVAR MATERIAL</button>
        </div>
        <div id="materiaisGrid" class="galeria-grid"></div>
    </div>
</div>

<div id="audiosModal" class="galeria-modal">
    <div class="galeria-caixa">
        <div class="galeria-topo">
            <h2>🔊 Galeria de Áudios</h2>
            <button id="fecharAudios">FECHAR</button>
        </div>
        <div class="botoes" style="margin-top:0; margin-bottom:18px;">
            <button id="apagarTodosAudios">🗑 APAGAR TODOS</button>
        </div>
        <div id="audiosGrid" class="galeria-grid"></div>
    </div>
</div>

<script>

// ======================================================
// LOGS ESP32
// ======================================================

const logsLista = document.getElementById("logsLista");
const atualizarLogsBtn = document.getElementById("atualizarLogs");
const copiarLogsBtn = document.getElementById("copiarLogs");
const limparLogsBtn = document.getElementById("limparLogs");
const filtrosLogs = document.querySelectorAll(".filtro-log");

let filtroLogAtual = "TODOS";
let ultimoSnapshotLogs = [];

function iconeNivel(nivel) {
    if (nivel === "OK") return "🟢";
    if (nivel === "ERRO") return "🔴";
    if (nivel === "AVISO") return "🟡";
    return "🔵";
}

function renderizarLogs() {
    // Guarda a posição atual da barra antes de reconstruir a lista.
    // Assim a atualização automática não "puxa" o usuário de volta para cima.
    const posicaoScrollAntes = logsLista.scrollTop;

    const filtrados = ultimoSnapshotLogs.filter(function(item) {
        return filtroLogAtual === "TODOS" || item.nivel === filtroLogAtual;
    });

    if (filtrados.length === 0) {
        logsLista.innerHTML =
            '<div class="logs-vazio">Nenhum log neste filtro.</div>';
        return;
    }

    logsLista.innerHTML = "";

    filtrados.forEach(function(item) {
        const caixa = document.createElement("div");
        caixa.className = "log-item log-" + item.nivel;

        const cab = document.createElement("div");
        cab.className = "log-cabecalho";

        const nivel = document.createElement("span");
        nivel.className = "log-nivel";
        nivel.textContent = iconeNivel(item.nivel) + " " + item.nivel;

        const hora = document.createElement("span");
        hora.className = "log-hora";
        hora.textContent = item.hora;

        const msg = document.createElement("div");
        msg.className = "log-msg";
        msg.textContent = item.mensagem;

        cab.appendChild(nivel);
        cab.appendChild(hora);
        caixa.appendChild(cab);
        caixa.appendChild(msg);
        logsLista.appendChild(caixa);
    });

    // Mantém exatamente a posição em que o usuário estava lendo.
    // Se estava no topo, continua no topo. Se desceu, continua onde parou.
    logsLista.scrollTop = Math.min(
        posicaoScrollAntes,
        Math.max(0, logsLista.scrollHeight - logsLista.clientHeight)
    );
}

async function carregarLogs() {
    if (carregarLogs.emCurso) return;
    carregarLogs.emCurso = true;
    try {
        const resposta = await fetch(
            "/api/logs?t=" + Date.now(),
            { cache: "no-store", signal: AbortSignal.timeout(15000) }
        );

        const dados = await resposta.json();

        if (!resposta.ok) {
            throw new Error(dados.erro || "Erro ao consultar logs");
        }

        ultimoSnapshotLogs = (dados.logs || []).slice(0, 20);
        renderizarLogs();

    } catch (erro) {
        logsLista.innerHTML =
            '<div class="logs-vazio">Erro ao consultar logs.</div>';
    }
    finally { carregarLogs.emCurso = false; }
}

filtrosLogs.forEach(function(botao) {
    botao.onclick = function() {
        filtrosLogs.forEach(function(b) {
            b.classList.remove("ativo");
        });

        botao.classList.add("ativo");
        filtroLogAtual = botao.dataset.nivel;
        renderizarLogs();
    };
});

atualizarLogsBtn.onclick = carregarLogs;

copiarLogsBtn.onclick = async function() {
    const itens = ultimoSnapshotLogs.slice(0, 20).reverse();

    if (itens.length === 0) {
        const original = copiarLogsBtn.textContent;
        copiarLogsBtn.textContent = "SEM LOGS";
        setTimeout(() => copiarLogsBtn.textContent = original, 1200);
        return;
    }

    const texto = itens.map(function(item) {
        return "[" + item.hora + "] [" + item.nivel + "] " + item.mensagem;
    }).join("\\n");

    try {
        await navigator.clipboard.writeText(texto);
    } catch (erro) {
        const area = document.createElement("textarea");
        area.value = texto;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.focus();
        area.select();
        document.execCommand("copy");
        document.body.removeChild(area);
    }

    const original = copiarLogsBtn.textContent;
    copiarLogsBtn.textContent = "✅ COPIADO";
    setTimeout(() => copiarLogsBtn.textContent = original, 1500);
};

limparLogsBtn.onclick = async function() {
    try {
        await fetch("/api/logs", { method: "DELETE" });
        ultimoSnapshotLogs = [];
        renderizarLogs();
    } catch (erro) {
        // Mantém a tela atual caso a limpeza falhe.
    }
};

// Atualização quase em tempo real, sem interferir no WebSocket da ESP32.
carregarLogs();
setInterval(carregarLogs, 1500);


let mediaRecorder = null;
let partes = [];
let audioBlob = null;
let audioAtualId = null;

const botaoGravar = document.getElementById("gravar");
const botaoParar = document.getElementById("parar");
const botaoEnviar = document.getElementById("enviar");
const player = document.getElementById("player");
const mensagem = document.getElementById("mensagem");
const botaoTirarFoto = document.getElementById("tirarFoto");
const botaoGaleria = document.getElementById("galeria");
const botaoResetLimpo = document.getElementById("resetLimpo");
const botaoUploadEsp = document.getElementById("uploadEsp");
const arquivoEspInput = document.getElementById("arquivoEsp");
const mensagemUploadEsp = document.getElementById("mensagemUploadEsp");
const botaoUploadMaterialBase = document.getElementById("uploadMaterialBase");
const materialBaseInput = document.getElementById("materialBaseInput");
const mensagemMaterialBase = document.getElementById("mensagemMaterialBase");
const materiaisModal = document.getElementById("materiaisModal");
const materiaisGrid = document.getElementById("materiaisGrid");
const fecharMateriais = document.getElementById("fecharMateriais");
const novoMaterialGaleria = document.getElementById("novoMaterialGaleria");
const desativarMaterial = document.getElementById("desativarMaterial");
const mensagemCamera = document.getElementById("mensagemCamera");
const galeriaModal = document.getElementById("galeriaModal");
const galeriaGrid = document.getElementById("galeriaGrid");
const fecharGaleria = document.getElementById("fecharGaleria");
const botaoAudiosGaleria = document.getElementById("audiosGaleria");
const audiosModal = document.getElementById("audiosModal");
const audiosGrid = document.getElementById("audiosGrid");
const fecharAudios = document.getElementById("fecharAudios");
const apagarTodosAudios = document.getElementById("apagarTodosAudios");


// Galeria adicional: isolada das fotos e do fluxo de áudio.
const resolucoesModal = document.getElementById("resolucoesModal");
let atualizadorResolucoes = null;
let playerResolucaoAtivo = null;
let assinaturaResolucoes = null;
let consultaResolucoesAtiva = false;
let fotoResolucoesSelecionada = null;
let origemGaleriaFotos = false;
let scrollGaleriaFotos = 0;
const visualizarResolucaoModal = document.getElementById("visualizarResolucaoModal");
// Compartilha o arquivo de imagem, nunca o link.
function botaoCompartilharImagem(item) {
    const botao = document.createElement("button");
    botao.type = "button";
    botao.textContent = "📲 COMPARTILHAR NO WHATSAPP";
    botao.style.cssText = "display:block;margin:8px;width:calc(100% - 16px);padding:12px;background:#128c7e;color:white;";
    let arquivo = null;
    let preparando = false;
    botao.onclick = async function() {
        if (!navigator.share || !navigator.canShare) {
            alert("Este navegador não permite compartilhar arquivos. Use o navegador do celular ou o botão de baixar imagem.");
            return;
        }
        if (preparando) return;
        if (!arquivo) {
            preparando = true;
            botao.disabled = true;
            botao.textContent = "PREPARANDO FOTO...";
            try {
                const r = await fetch(item.url);
                if (!r.ok) throw new Error("Não foi possível carregar a imagem.");
                const blob = await r.blob();
                if (!blob.type.startsWith("image/")) throw new Error("Arquivo não é uma imagem.");
                arquivo = new File([blob], item.nome, {type: blob.type});
            } catch(e) { alert(e.message); }
            finally { preparando = false; botao.disabled = false; botao.textContent = "📲 COMPARTILHAR NO WHATSAPP"; }
            if (!arquivo) return;
        }
        if (!navigator.canShare({files:[arquivo]})) {
            alert("Este navegador não permite compartilhar esta imagem. Use o botão de baixar.");
            return;
        }
        if (navigator.userActivation && !navigator.userActivation.isActive) {
            botao.textContent = "📲 FOTO PRONTA — TOQUE PARA COMPARTILHAR";
            return;
        }
        try { await navigator.share({files:[arquivo]}); }
        catch(e) {
            if (e.name === "NotAllowedError") botao.textContent = "📲 FOTO PRONTA — TOQUE PARA COMPARTILHAR";
            else if (e.name !== "AbortError") alert("Não foi possível compartilhar: " + e.message);
        }
    };
    return botao;
}
function visualizarResolucao(item, origem = "resolucoes") {
    document.getElementById("tituloVisualizarResolucao").textContent = origem === "fotos" ? "Foto original" : "Resolução";
    document.getElementById("voltarResolucoes").textContent = origem === "fotos" ? "← VOLTAR PARA GALERIA" : "← VOLTAR PARA RESOLUÇÕES";
    document.getElementById("imagemVisualizarResolucao").src = item.url;
    visualizarResolucaoModal.classList.add("aberta");
    visualizarResolucaoModal.scrollTop = 0;
}
function voltarResolucoes() {
    visualizarResolucaoModal.classList.remove("aberta");
    document.getElementById("imagemVisualizarResolucao").removeAttribute("src");
}
document.getElementById("voltarResolucoes").onclick = voltarResolucoes;
visualizarResolucaoModal.onclick = function(e) {
    if (e.target === visualizarResolucaoModal) voltarResolucoes();
};
async function carregarResolucoes() {
    if (consultaResolucoesAtiva) return;
    consultaResolucoesAtiva = true;
    const fotoConsulta = fotoResolucoesSelecionada;
    try {
        const filtro = fotoResolucoesSelecionada ? "&foto=" + encodeURIComponent(fotoResolucoesSelecionada) : "";
        const r = await fetch("/api/resolucoes?t=" + Date.now() + filtro, {cache:"no-store"});
        const dados = await r.json();
        if (!r.ok) throw new Error("Falha ao consultar resoluções");
        if (fotoConsulta !== fotoResolucoesSelecionada || !resolucoesModal.classList.contains("aberta")) return;
        const grid = document.getElementById("resolucoesGrid");
        const assinatura = JSON.stringify((dados.imagens || []).map(i => [i.nome, i.audio_estado, i.audio_url, i.audio_erro, i.audio_progresso]));
        if (assinatura !== assinaturaResolucoes) {
        assinaturaResolucoes = assinatura;
        if (!grid.children.length) grid.textContent = "";
        const cardsAnteriores = new Map(Array.from(grid.children).filter(c => c.dataset.nome).map(c => [c.dataset.nome, c]));
        const nomesAtuais = new Set((dados.imagens || []).map(i => i.nome));
        for (const c of Array.from(grid.childNodes)) if (!c.dataset || !nomesAtuais.has(c.dataset.nome)) c.remove();
        // Exibe as resoluções na ordem numérica crescente: 1, 2, 3...
        // Mantém a ordem recebida para arquivos sem número identificável.
        const imagensOrdenadas = [...(dados.imagens || [])].sort((a, b) => {
            const numero = item => {
                const match = String(item.nome || "").match(/__(\d+)_/);
                return match ? Number(match[1]) : Number.POSITIVE_INFINITY;
            };
            return numero(a) - numero(b);
        });
        imagensOrdenadas.forEach(item => {
            const anterior = cardsAnteriores.get(item.nome);
            if (anterior) { anterior.atualizarAudio(item); return; }
            const card = document.createElement("div"); card.className = "foto-card"; card.dataset.nome = item.nome;
            const a = document.createElement("button"); a.type = "button";
            a.style.cssText = "display:block;width:100%;padding:0;background:transparent;border-radius:0;";
            a.setAttribute("aria-label", "Ampliar resolução " + item.nome);
            a.onclick = function() { visualizarResolucao(item); };
            const img = document.createElement("img"); img.src = item.url; img.alt = item.nome;
            a.appendChild(img); card.appendChild(a);
            const info = document.createElement("div"); info.className = "foto-info";
            const indice = item.nome.match(/__(\\d+)_/);
            info.textContent = indice ? "Resolução " + Number(indice[1]) : item.nome;
            card.appendChild(info);
            // Link de download individual, compatível com celular e computador.
            const baixar = document.createElement("a");
            baixar.href = "/resolucoes/baixar/" + encodeURIComponent(item.nome);
            baixar.textContent = "⬇️ BAIXAR IMAGEM";
            baixar.setAttribute("aria-label", "Baixar " + (indice ? "resolução " + Number(indice[1]) : item.nome));
            baixar.style.cssText = "display:block;margin:8px;padding:12px;text-align:center;background:#238636;color:white;border-radius:8px;font-weight:bold;text-decoration:none;touch-action:manipulation;";
            card.appendChild(baixar);
            card.appendChild(botaoCompartilharImagem(item));
            const ouvir = document.createElement("button");
            ouvir.type = "button";
            ouvir.style.cssText = "display:block;margin:8px;width:calc(100% - 16px);padding:12px;";
            const player = document.createElement("audio");
            player.controls = true;
            player.preload = "none";
            player.style.cssText = "display:none;width:100%;margin:8px 0;";
            player.onplay = () => {
                if (playerResolucaoAtivo && playerResolucaoAtivo !== player) playerResolucaoAtivo.pause();
                playerResolucaoAtivo = player;
            };
            const detalheAudio = document.createElement("div");
            detalheAudio.style.cssText = "padding:8px;color:#f0b7a9;font-size:12px;overflow-wrap:anywhere;";
            let atual = item;
            card.atualizarAudio = function(novo) {
                atual = novo;
                const estado = novo.audio_estado;
                const rotulos = {aguardando:"⏳ AGUARDANDO ÁUDIO", gerando:"⏳ GERANDO ÁUDIO...", pronto:"🔊 ESCUTAR ÁUDIO", erro:"🔄 TENTAR NOVAMENTE", disponivel:"🎵 CRIAR ÁUDIO", indisponivel:"ÁUDIO INDISPONÍVEL"};
                ouvir.textContent = rotulos[estado] || rotulos.indisponivel;
                ouvir.disabled = !["pronto", "erro", "disponivel"].includes(estado);
                ouvir.title = novo.audio_erro || "";
                detalheAudio.textContent = novo.audio_erro || (estado === "gerando" && novo.audio_progresso ? "Parte " + novo.audio_progresso : "");
                detalheAudio.style.display = detalheAudio.textContent ? "block" : "none";
                if (estado === "pronto" && novo.audio_url) {
                    if (player.getAttribute("src") !== novo.audio_url) player.src = novo.audio_url;
                    player.style.display = "block";
                } else {
                    player.pause();
                    player.removeAttribute("src");
                    player.style.display = "none";
                }
                ouvir.style.background = estado === "pronto" ? "#2563eb" : estado === "erro" ? "#b91c1c" : estado === "gerando" ? "#b45309" : "#64748b";
            };
            card.atualizarAudio(item);
            ouvir.onclick = async function() {
                try {
                    if (atual.audio_estado === "pronto") {
                        if (playerResolucaoAtivo && playerResolucaoAtivo !== player) playerResolucaoAtivo.pause();
                        if (player.getAttribute("src") !== atual.audio_url) player.src = atual.audio_url;
                        player.style.display = "block";
                        playerResolucaoAtivo = player;
                        await player.play();
                    } else {
                        ouvir.disabled = true;
                        ouvir.textContent = "⏳ AGUARDANDO ÁUDIO";
                        const resposta = await fetch("/api/resolucoes/audio/" + encodeURIComponent(item.nome), {method:"POST"});
                        const dadosAudio = await resposta.json();
                        if (!resposta.ok) throw new Error(dadosAudio.erro || "Falha ao solicitar áudio");
                        await carregarResolucoes();
                    }
                } catch(e) { assinaturaResolucoes = null; ouvir.disabled = false; ouvir.textContent = "🔄 TENTAR NOVAMENTE"; alert(e.message); }
            };
            card.appendChild(ouvir); card.appendChild(detalheAudio); card.appendChild(player);
            grid.appendChild(card);
        });
        if (!dados.imagens || !dados.imagens.length) grid.textContent = "Ainda não há resoluções prontas para esta foto.";
        }
        const ativos = (dados.jobs || []).filter(j => j.estado !== "concluido");
        document.getElementById("resolucoesEstado").textContent = ativos.length
            ? "⏳ Gerando imagens: " + ativos.map(j => j.concluidos + "/" + j.total).join(", ")
            : "Resoluções disponíveis: " + (dados.imagens || []).length;
    } catch(e) { document.getElementById("resolucoesEstado").textContent = "Erro: " + e.message; }
    finally { consultaResolucoesAtiva = false; }
}
function abrirBibliotecaResolucoes(foto = null, veioDaGaleria = false) {
    origemGaleriaFotos = veioDaGaleria;
    document.getElementById("voltarGaleriaFotos").style.display = veioDaGaleria ? "inline-block" : "none";
    assinaturaResolucoes = null;
    fotoResolucoesSelecionada = foto;
    resolucoesModal.querySelector("h2").textContent = foto
        ? "📐 Resoluções da foto: " + foto
        : "📐 Resoluções automáticas";
    resolucoesModal.classList.add("aberta");
    clearInterval(atualizadorResolucoes);
    carregarResolucoes();
    atualizadorResolucoes = setInterval(carregarResolucoes, 2000);
}
document.getElementById("abrirResolucoes").onclick = function() {
    abrirBibliotecaResolucoes();
};
function fecharBibliotecaResolucoes() {
    if (playerResolucaoAtivo) playerResolucaoAtivo.pause();
    playerResolucaoAtivo = null;
    voltarResolucoes();
    resolucoesModal.classList.remove("aberta"); clearInterval(atualizadorResolucoes);
    if (origemGaleriaFotos) {
        galeriaModal.classList.add("aberta");
        galeriaModal.scrollTop = scrollGaleriaFotos;
    }
    origemGaleriaFotos = false;
}
document.getElementById("fecharResolucoes").onclick = fecharBibliotecaResolucoes;
document.getElementById("voltarGaleriaFotos").onclick = fecharBibliotecaResolucoes;
resolucoesModal.onclick = function(e) {
    if (e.target === resolucoesModal) document.getElementById("fecharResolucoes").click();
};

// ======================================================
// STATUS ESP32
// ======================================================

async function atualizarStatusIA() {
    if (atualizarStatusIA.emCurso) return;
    atualizarStatusIA.emCurso = true;
    try {
        const resposta = await fetch("/api/status-ia?t=" + Date.now(), { cache: "no-store", signal: AbortSignal.timeout(15000) });
        const dados = await resposta.json();
        document.getElementById("iaStatusTitulo").textContent = dados.titulo || "⚪ IA AGUARDANDO";
        document.getElementById("iaStatusDetalhe").textContent = dados.detalhe || "";
        document.getElementById("sistemaOcupacao").textContent =
            dados.sistema_livre ? "🟢 SISTEMA LIVRE" : "🟠 SISTEMA OCUPADO";
        document.getElementById("iaStatusTempo").textContent =
            "Neste estado há " + (dados.segundos || 0) + " s";
    } catch (erro) {
        document.getElementById("iaStatusTitulo").textContent = "🔴 STATUS DA IA INDISPONÍVEL";
        document.getElementById("iaStatusDetalhe").textContent = "Não foi possível consultar o estado atual.";
    }
    finally { atualizarStatusIA.emCurso = false; }
}
atualizarStatusIA();
setInterval(atualizarStatusIA, 1000);

async function atualizarESP() {

    if (atualizarESP.emCurso) return;
    atualizarESP.emCurso = true;
    try {

        const resposta = await fetch(
            "/status?t=" + Date.now(),
            { cache: "no-store", signal: AbortSignal.timeout(15000) }
        );

        const dados = await resposta.json();

        const status = document.getElementById("espStatus");
        const detalhe = document.getElementById("espDetalhe");

        if (dados.esp32_online) {

            status.textContent = "🟢 ESP32 CONECTADA";
            status.className = "online";

            detalhe.textContent = "WebSocket ativo";

        } else {

            status.textContent = "🔴 ESP32 DESCONECTADA";
            status.className = "offline";

            detalhe.textContent = "Aguardando ESP32...";

        }

    } catch (erro) {

        document.getElementById("espDetalhe").textContent =
            "Erro ao consultar servidor";

    }
    finally { atualizarESP.emCurso = false; }
}

atualizarESP();

setInterval(atualizarESP, 2000);


// ======================================================
// GRAVAR
// ======================================================

botaoGravar.onclick = async function() {

    try {

        const stream = await navigator.mediaDevices.getUserMedia({
            audio: true
        });

        partes = [];
        audioBlob = null;
        audioAtualId = null;

        mediaRecorder = new MediaRecorder(stream);

        mediaRecorder.ondataavailable = function(evento) {

            if (evento.data.size > 0) {
                partes.push(evento.data);
            }

        };

        mediaRecorder.onstop = function() {

            audioBlob = new Blob(
                partes,
                {
                    type: mediaRecorder.mimeType || "audio/webm"
                }
            );

            const url = URL.createObjectURL(audioBlob);

            player.src = url;

            botaoEnviar.disabled = false;

            mensagem.textContent =
                "✅ Gravação pronta. Ouça e depois envie.";

            stream.getTracks().forEach(
                track => track.stop()
            );

        };

        mediaRecorder.start();

        botaoGravar.disabled = true;
        botaoParar.disabled = false;
        botaoEnviar.disabled = true;

        mensagem.textContent = "🔴 Gravando...";

    } catch (erro) {

        mensagem.textContent =
            "❌ Não foi possível acessar o microfone.";

    }
};


// ======================================================
// PARAR
// ======================================================

botaoParar.onclick = function() {

    if (
        mediaRecorder &&
        mediaRecorder.state !== "inactive"
    ) {
        mediaRecorder.stop();
    }

    botaoGravar.disabled = false;
    botaoParar.disabled = true;

};


// ======================================================
// ENVIAR
// ======================================================

botaoEnviar.onclick = async function() {

    if (!audioBlob) {
        return;
    }

    botaoEnviar.disabled = true;

    mensagem.textContent =
        "📤 Enviando e convertendo áudio...";

    const formulario = new FormData();

    formulario.append(
        "audio",
        audioBlob,
        "gravacao.webm"
    );

    try {

        const resposta = await fetch(
            "/enviar-audio",
            {
                method: "POST",
                body: formulario
            }
        );

        const dados = await resposta.json();

        if (!resposta.ok) {

            mensagem.textContent =
                "❌ " +
                (dados.erro || "Erro ao enviar áudio.");

            botaoEnviar.disabled = false;

            return;
        }

        audioAtualId = dados.audio_id;

        mensagem.textContent =
            "📡 WAV pronto. ESP32 avisada. Aguardando download...";

        verificarConfirmacao();

    } catch (erro) {

        mensagem.textContent =
            "❌ Erro de comunicação com o servidor.";

        botaoEnviar.disabled = false;

    }
};


// ======================================================
// CONFIRMAÇÃO
// ======================================================

async function verificarConfirmacao() {

    if (!audioAtualId) {
        return;
    }

    try {

        const resposta = await fetch(
            "/audio-status/" +
            audioAtualId +
            "?t=" +
            Date.now(),
            {
                cache: "no-store"
            }
        );

        const dados = await resposta.json();

        if (dados.recebido === true) {

            mensagem.textContent =
                "✅ ÁUDIO WAV RECEBIDO PELA ESP32";

            botaoEnviar.disabled = false;

            return;
        }

        mensagem.textContent =
            "📡 Aguardando a ESP32 receber o WAV...";

        setTimeout(
            verificarConfirmacao,
            1000
        );

    } catch (erro) {

        setTimeout(
            verificarConfirmacao,
            2000
        );

    }
}




// ======================================================
// UPLOAD DE ARQUIVO DIRETO PARA /downloads DA ESP32
// ======================================================

botaoUploadEsp.onclick = function() {
    arquivoEspInput.value = "";
    arquivoEspInput.click();
};

arquivoEspInput.onchange = async function() {
    const arquivo = arquivoEspInput.files && arquivoEspInput.files[0];
    if (!arquivo) return;

    botaoUploadEsp.disabled = true;
    mensagemUploadEsp.textContent = "📤 Enviando " + arquivo.name + " para o servidor...";

    const formulario = new FormData();
    formulario.append("arquivo", arquivo, arquivo.name);

    try {
        const resposta = await fetch("/upload-para-esp", {
            method: "POST",
            body: formulario
        });

        const dados = await resposta.json();

        if (!resposta.ok) {
            throw new Error(dados.erro || "Falha ao enviar arquivo.");
        }

        mensagemUploadEsp.textContent =
            "⬇️ ESP32 baixando " + dados.nome + " para /downloads...";

        const id = dados.arquivo_id;

        async function verificarArquivo() {
            try {
                const r = await fetch("/arquivo-esp-status/" + id + "?t=" + Date.now(), {
                    cache: "no-store"
                });
                const status = await r.json();

                if (status.salvo === true) {
                    mensagemUploadEsp.textContent =
                        "✅ " + status.nome + " salvo em /downloads/" + status.nome;
                    botaoUploadEsp.disabled = false;
                    return;
                }

                if (status.erro) {
                    throw new Error(status.erro);
                }

                setTimeout(verificarArquivo, 1000);
            } catch (erro) {
                mensagemUploadEsp.textContent = "❌ " + erro.message;
                botaoUploadEsp.disabled = false;
            }
        }

        verificarArquivo();

    } catch (erro) {
        mensagemUploadEsp.textContent = "❌ " + erro.message;
        botaoUploadEsp.disabled = false;
    }
};

// ======================================================
// GALERIA DE MATERIAIS DA IA
// ======================================================

botaoUploadMaterialBase.onclick = async function() {
    materiaisModal.classList.add("aberta");
    await carregarMateriais();
};

novoMaterialGaleria.onclick = function() {
    materialBaseInput.value = "";
    materialBaseInput.click();
};

fecharMateriais.onclick = function() {
    materiaisModal.classList.remove("aberta");
};

materiaisModal.onclick = function(evento) {
    if (evento.target === materiaisModal) materiaisModal.classList.remove("aberta");
};

materialBaseInput.onchange = async function() {
    const arquivo = materialBaseInput.files && materialBaseInput.files[0];
    if (!arquivo) return;
    novoMaterialGaleria.disabled = true;
    mensagemMaterialBase.textContent = "📤 Adicionando material à galeria...";
    const formulario = new FormData();
    formulario.append("arquivo", arquivo, arquivo.name);
    try {
        const resposta = await fetch("/material-base", {method:"POST", body:formulario});
        const dados = await resposta.json();
        if (!resposta.ok) throw new Error(dados.erro || "Falha ao enviar material.");
        mensagemMaterialBase.textContent = "✅ Material ativo: " + dados.nome;
        await carregarMateriais();
    } catch (erro) {
        mensagemMaterialBase.textContent = "❌ " + erro.message;
    } finally {
        novoMaterialGaleria.disabled = false;
    }
};

async function carregarMateriais() {
    materiaisGrid.innerHTML = '<div class="galeria-vazia">Carregando materiais...</div>';
    try {
        const resposta = await fetch("/api/materiais?t=" + Date.now(), {cache:"no-store"});
        const dados = await resposta.json();
        if (!resposta.ok) throw new Error(dados.erro || "Erro ao carregar materiais.");
        if (!dados.materiais || dados.materiais.length === 0) {
            materiaisGrid.innerHTML = '<div class="galeria-vazia">Nenhum material cadastrado.</div>';
            return;
        }
        materiaisGrid.innerHTML = "";
        dados.materiais.forEach(function(mat) {
            const card=document.createElement("div");
            card.className="material-card" + (mat.ativo ? " ativo" : "");
            const nome=document.createElement("div");
            nome.className="material-nome"; nome.textContent=(mat.ativo ? "🟢 " : "⚪ ") + mat.nome;
            const status=document.createElement("div");
            status.className="material-status"; status.textContent=mat.ativo ? "MATERIAL ATIVO" : "Disponível";
            const acoes=document.createElement("div"); acoes.className="material-acoes";
            if (!mat.ativo) {
                const usar=document.createElement("button"); usar.className="usar-material"; usar.textContent="USAR ESTE";
                usar.onclick=async function(){
                    const r=await fetch("/material-base/ativar", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({file_id:mat.file_id})});
                    const d=await r.json(); if(!r.ok){alert(d.erro||"Falha ao ativar.");return;}
                    mensagemMaterialBase.textContent="✅ Material ativo: " + d.nome; await carregarMateriais();
                };
                acoes.appendChild(usar);
            }
            const excluir=document.createElement("button"); excluir.className="excluir-material"; excluir.textContent="🗑 EXCLUIR";
            excluir.onclick=async function(){
                if(!confirm("Excluir " + mat.nome + " da galeria?")) return;
                const r=await fetch("/material-base/"+encodeURIComponent(mat.file_id),{method:"DELETE"});
                const d=await r.json(); if(!r.ok){alert(d.erro||"Falha ao excluir.");return;}
                await consultarMaterialBase(); await carregarMateriais();
            };
            acoes.appendChild(excluir); card.appendChild(nome); card.appendChild(status); card.appendChild(acoes); materiaisGrid.appendChild(card);
        });
    } catch(erro) { materiaisGrid.innerHTML='<div class="galeria-vazia">❌ '+erro.message+'</div>'; }
}

desativarMaterial.onclick = async function() {
    const r=await fetch("/material-base/desativar",{method:"POST"});
    const d=await r.json();
    if(!r.ok){alert(d.erro||"Falha ao desativar.");return;}
    mensagemMaterialBase.textContent="⚪ Nenhum material-base ativo.";
    await carregarMateriais();
};

async function consultarMaterialBase() {
    try {
        const resposta=await fetch("/material-base/status?t="+Date.now(),{cache:"no-store"});
        const dados=await resposta.json();
        mensagemMaterialBase.textContent=dados.ativo ? "✅ Material ativo: "+(dados.nome||"arquivo configurado") : "⚪ Nenhum material-base ativo.";
    } catch(erro) {}
}
consultarMaterialBase();

// ======================================================
// GALERIA DE ÁUDIOS
// ======================================================

botaoAudiosGaleria.onclick = async function() {
    audiosModal.classList.add("aberta");
    await carregarAudios();
};

fecharAudios.onclick = function() {
    audiosModal.classList.remove("aberta");
};

audiosModal.onclick = function(evento) {
    if (evento.target === audiosModal) audiosModal.classList.remove("aberta");
};

async function carregarAudios() {
    audiosGrid.innerHTML = '<div class="galeria-vazia">Carregando áudios...</div>';

    try {
        const resposta = await fetch("/api/audios?t=" + Date.now(), {cache:"no-store"});
        const dados = await resposta.json();
        if (!resposta.ok) throw new Error(dados.erro || "Erro ao carregar áudios.");

        if (!dados.audios || dados.audios.length === 0) {
            audiosGrid.innerHTML = '<div class="galeria-vazia">Ainda não há áudios no servidor.</div>';
            return;
        }

        audiosGrid.innerHTML = "";

        dados.audios.forEach(function(item) {
            const card = document.createElement("div");
            card.className = "audio-galeria-card";

            const titulo = document.createElement("div");
            titulo.className = "audio-galeria-titulo";
            titulo.textContent = "🔊 " + item.titulo;

            const info = document.createElement("div");
            info.className = "audio-galeria-info";
            info.textContent = item.hora + " • " + item.tamanho_formatado;

            const playerAudio = document.createElement("audio");
            playerAudio.controls = true;
            playerAudio.preload = "metadata";
            playerAudio.src = item.url;

            const acoes = document.createElement("div");
            acoes.className = "audio-galeria-acoes";

            const excluir = document.createElement("button");
            excluir.className = "excluir-audio";
            excluir.textContent = "🗑 EXCLUIR";
            excluir.onclick = async function() {
                if (!confirm("Excluir este áudio do servidor?")) return;

                const r = await fetch("/api/audios/" + encodeURIComponent(item.id), {
                    method:"DELETE"
                });
                const d = await r.json();

                if (!r.ok) {
                    alert(d.erro || "Não foi possível excluir o áudio.");
                    return;
                }

                await carregarAudios();
            };

            acoes.appendChild(excluir);
            card.appendChild(titulo);
            card.appendChild(info);
            card.appendChild(playerAudio);
            card.appendChild(acoes);
            audiosGrid.appendChild(card);
        });

    } catch (erro) {
        audiosGrid.innerHTML = '<div class="galeria-vazia">❌ ' + erro.message + '</div>';
    }
}

apagarTodosAudios.onclick = async function() {
    if (!confirm("Apagar TODOS os áudios que já foram recebidos pela ESP32?")) return;

    const r = await fetch("/api/audios", {method:"DELETE"});
    const d = await r.json();

    if (!r.ok) {
        alert(d.erro || "Não foi possível apagar os áudios.");
        return;
    }

    await carregarAudios();
};


// ======================================================
// CÂMERA
// ======================================================

botaoResetLimpo.onclick = async function() {
    const confirmou = window.confirm(
        "Limpar as memorias pendentes da ESP32 e reiniciar? Fotos e audios armazenados serao preservados."
    );

    if (!confirmou) return;

    botaoResetLimpo.disabled = true;
    mensagemCamera.textContent = "🧹 Solicitando reset limpo...";

    try {
        const resposta = await fetch("/reset-limpo", { method: "POST" });
        const dados = await resposta.json();

        if (!resposta.ok) {
            throw new Error(dados.erro || "Falha ao solicitar reset limpo.");
        }

        mensagemCamera.textContent =
            "✅ RESET LIMPO enviado. A ESP32 vai limpar os marcadores e reiniciar.";

        setTimeout(function() {
            botaoResetLimpo.disabled = false;
        }, 6000);

    } catch (erro) {
        mensagemCamera.textContent = "❌ " + erro.message;
        botaoResetLimpo.disabled = false;
    }
};


const fotoManualInput = document.getElementById("fotoManualInput");
const enviarFotoIA = document.getElementById("enviarFotoIA");
enviarFotoIA.onclick = function() {
    fotoManualInput.value = "";
    fotoManualInput.click();
};
fotoManualInput.onchange = async function() {
    const arquivo = fotoManualInput.files[0];
    if (!arquivo) return;
    enviarFotoIA.disabled = true;
    mensagemCamera.textContent = "📤 Preparando foto para a IA...";
    let url;
    try {
        url = URL.createObjectURL(arquivo);
        const img = new Image();
        img.src = url;
        await img.decode();
        const canvas = document.createElement("canvas");
        const escala = Math.min(1, 4096 / Math.max(img.naturalWidth, img.naturalHeight));
        canvas.width = Math.max(1, Math.round(img.naturalWidth * escala));
        canvas.height = Math.max(1, Math.round(img.naturalHeight * escala));
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "white";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.95));
        if (!jpeg) throw new Error("Não foi possível converter a imagem.");
        const r = await fetch("/upload-foto", {method:"POST", headers:{"Content-Type":"image/jpeg", "X-Foto-Manual":"1"}, body:jpeg});
        const d = await r.json();
        if (!r.ok) throw new Error(d.erro || "Falha no envio.");
        mensagemCamera.textContent = "✅ Foto enviada. Acompanhe a análise e as resoluções.";
        abrirBibliotecaResolucoes(d.nome);
    } catch (e) {
        mensagemCamera.textContent = "❌ " + e.message;
    } finally {
        if (url) URL.revokeObjectURL(url);
        enviarFotoIA.disabled = false;
    }
};

botaoTirarFoto.onclick = async function() {

    botaoTirarFoto.disabled = true;
    mensagemCamera.textContent = "📷 Enviando comando para a ESP32...";

    try {

        const resposta = await fetch(
            "/tirar-foto",
            {
                method: "POST"
            }
        );

        const dados = await resposta.json();

        if (!resposta.ok) {
            mensagemCamera.textContent =
                "❌ " + (dados.erro || "Não foi possível solicitar a foto.");
            botaoTirarFoto.disabled = false;
            return;
        }

        mensagemCamera.textContent =
            "✅ Comando enviado. A ESP32 vai tirar a foto, salvar no cartão e reiniciar.";

        // O botão é liberado novamente depois de alguns segundos,
        // pois a ESP32 reinicia após salvar a foto.
        setTimeout(function() {
            botaoTirarFoto.disabled = false;
        }, 5000);

    } catch (erro) {

        mensagemCamera.textContent =
            "❌ Erro de comunicação com o servidor.";

        botaoTirarFoto.disabled = false;
    }
};


async function carregarGaleria() {
    galeriaGrid.innerHTML = '<div class="galeria-vazia">Carregando...</div>';

    try {
        const resposta = await fetch("/api/galeria");
        const dados = await resposta.json();

        if (!resposta.ok) {
            throw new Error(dados.erro || "Erro ao carregar galeria");
        }

        if (!dados.fotos || dados.fotos.length === 0) {
            galeriaGrid.innerHTML =
                '<div class="galeria-vazia">Ainda não há fotos recebidas.</div>';
            return;
        }

        galeriaGrid.innerHTML = "";

        dados.fotos.forEach(function(foto) {
            const card = document.createElement("div");
            card.className = "foto-card";

            const img = document.createElement("img");
            img.src = foto.url;
            img.alt = foto.nome;
            img.loading = "lazy";
            const ampliar = document.createElement("button");
            ampliar.type = "button";
            ampliar.style.cssText = "display:block;width:100%;padding:0;background:transparent;border-radius:0;";
            ampliar.setAttribute("aria-label", "Ampliar foto " + foto.nome);
            ampliar.onclick = function() { visualizarResolucao(foto, "fotos"); };
            ampliar.appendChild(img);

            const info = document.createElement("div");
            info.className = "foto-info";
            info.textContent = foto.nome;

            card.appendChild(ampliar);
            card.appendChild(info);
            const botaoResolucoes = document.createElement("button");
            botaoResolucoes.type = "button";
            botaoResolucoes.textContent = "📐 Ver resoluções desta foto";
            botaoResolucoes.style.cssText = "margin:8px;width:calc(100% - 16px);padding:10px;cursor:pointer;";
            botaoResolucoes.onclick = function() {
                scrollGaleriaFotos = galeriaModal.scrollTop;
                galeriaModal.classList.remove("aberta");
                abrirBibliotecaResolucoes(foto.nome, true);
            };
            card.appendChild(botaoResolucoes);
            const baixarFoto = document.createElement("a");
            baixarFoto.href = "/galeria/baixar/" + encodeURIComponent(foto.nome);
            baixarFoto.textContent = "⬇️ BAIXAR FOTO";
            baixarFoto.setAttribute("download", foto.nome);
            baixarFoto.style.cssText = "display:block;margin:8px;padding:12px;text-align:center;background:#238636;color:white;border-radius:8px;font-weight:bold;text-decoration:none;touch-action:manipulation;";
            card.appendChild(baixarFoto);
            card.appendChild(botaoCompartilharImagem(foto));
            galeriaGrid.appendChild(card);
        });

    } catch (erro) {
        galeriaGrid.innerHTML =
            '<div class="galeria-vazia">Erro ao carregar a galeria.</div>';
    }
}

botaoGaleria.onclick = async function() {
    galeriaModal.classList.add("aberta");
    await carregarGaleria();
};

fecharGaleria.onclick = function() {
    galeriaModal.classList.remove("aberta");
};

galeriaModal.onclick = function(evento) {
    if (evento.target === galeriaModal) {
        galeriaModal.classList.remove("aberta");
    }
};

</script>

</body>
</html>
""")


# =========================================================
# STATUS
# =========================================================

@app.route("/status")
def status():

    segundos = segundos_desde_ultimo_sinal()

    if segundos is None:
        segundos_formatados = None
    else:
        segundos_formatados = round(segundos, 1)

    return jsonify({
        "esp32_online": esp_esta_online(),
        "segundos_desde_sinal": segundos_formatados
    })


# =========================================================
# RECEBER WEBM E CONVERTER PARA WAV
# =========================================================

@app.route("/api/status-ia")
def api_status_ia():
    with lock:
        dados = dict(status_ia)
    segundos = max(0, int(time.time() - dados.get("inicio", time.time())))
    return jsonify({
        "ok": True,
        "estado": dados.get("estado", "AGUARDANDO"),
        "titulo": dados.get("titulo", "⚪ IA AGUARDANDO"),
        "detalhe": dados.get("detalhe", ""),
        "segundos": segundos,
        "sistema_livre": str(dados.get("estado", "AGUARDANDO")).upper().strip() == "AGUARDANDO"
    })


@app.route("/enviar-audio", methods=["POST"])
def enviar_audio():

    global esp_ws

    if "audio" not in request.files:

        return jsonify({
            "erro": "Nenhum áudio recebido."
        }), 400

    if not esp_esta_online():

        return jsonify({
            "erro": "ESP32 está desconectada."
        }), 503

    arquivo = request.files["audio"]

    audio_id = uuid.uuid4().hex[:12]

    caminho_webm = os.path.join(
        AUDIO_DIR,
        audio_id + ".webm"
    )

    caminho_wav = os.path.join(
        AUDIO_DIR,
        audio_id + ".wav"
    )

    arquivo.save(caminho_webm)

    print(
        ">>> WEBM RECEBIDO:",
        caminho_webm,
        flush=True
    )

    # =====================================================
    # WEBM -> WAV PCM
    #
    # 8000 Hz
    # mono
    # PCM signed 16-bit little endian
    # =====================================================

    try:

        comando_ffmpeg = [
            FFMPEG,
            "-y",
            "-i",
            caminho_webm,
            "-vn",
            "-af",
            filtro_volume_audio(),
            "-acodec",
            "pcm_s16le",
            "-ar",
            "8000",
            "-ac",
            "1",
            caminho_wav
        ]

        resultado = subprocess.run(
            comando_ffmpeg,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30
        )

        if resultado.returncode != 0:

            erro_ffmpeg = resultado.stderr.decode(
                "utf-8",
                errors="ignore"
            )

            print(
                ">>> ERRO FFMPEG <<<",
                flush=True
            )

            print(
                erro_ffmpeg,
                flush=True
            )

            return jsonify({
                "erro": "Falha ao converter o áudio para WAV."
            }), 500

    except Exception as erro:

        print(
            "ERRO NA CONVERSAO:",
            erro,
            flush=True
        )

        return jsonify({
            "erro": "Erro durante conversão do áudio."
        }), 500

    # WebM não é mais necessário.

    try:

        os.remove(caminho_webm)

    except Exception:
        pass

    if not os.path.exists(caminho_wav):

        return jsonify({
            "erro": "O WAV não foi criado."
        }), 500

    tamanho_wav = os.path.getsize(caminho_wav)

    print(
        "================================",
        flush=True
    )

    print(
        ">>> WAV CRIADO COM SUCESSO <<<",
        flush=True
    )

    print(
        "ID:",
        audio_id,
        flush=True
    )

    print(
        "TAMANHO:",
        tamanho_wav,
        "bytes",
        flush=True
    )

    print(
        "FORMATO: PCM 16-bit / 8000 Hz / mono",
        flush=True
    )

    print(
        "================================",
        flush=True
    )

    with lock:

        audios[audio_id] = {
            "arquivo": caminho_wav,
            "recebido": False,
            "criado": time.time(),
            "menu": False,
            "tipo_galeria": "manual",
            "titulo_galeria": "Áudio manual",
            "tentativas_recuperacao": 0
        }

        socket_atual = esp_ws

    if socket_atual is None:

        return jsonify({
            "erro": "Canal da ESP32 não está disponível."
        }), 503

    try:

        comando = "NOVO_AUDIO|" + audio_id

        socket_atual.send(comando)

        print(
            "SERVIDOR -> ESP32:",
            comando,
            flush=True
        )

        # Áudio enviado manualmente pelo site também coloca o sistema
        # em OCUPADO. Quando a ESP32 confirmar AUDIO_REPRODUZIDO,
        # o handler já existente volta para AGUARDANDO e dispara
        # SISTEMA_LIVRE, fazendo as 3 piscadas.
        atualizar_status_ia(
            "AUDIO_MANUAL_ENVIADO",
            "📤 ÁUDIO ENVIADO PARA ESP32",
            "Áudio manual enviado. Aguardando a ESP32 terminar a reprodução."
        )

    except Exception as erro:

        print(
            "ERRO AO AVISAR ESP32:",
            erro,
            flush=True
        )

        return jsonify({
            "erro": "Falha ao enviar comando para ESP32."
        }), 500

    return jsonify({
        "ok": True,
        "audio_id": audio_id,
        "formato": "wav_pcm_s16le",
        "sample_rate": 8000,
        "canais": 1,
        "tamanho": tamanho_wav
    })



# =========================================================
# GALERIA DE ÁUDIOS
# Permite ouvir no navegador os mesmos WAVs enviados à ESP32.
# =========================================================

def _formatar_tamanho_audio(tamanho):
    tamanho = int(tamanho or 0)
    if tamanho >= 1024 * 1024:
        return f"{tamanho / (1024 * 1024):.1f} MB"
    if tamanho >= 1024:
        return f"{tamanho / 1024:.0f} KB"
    return f"{tamanho} B"


@app.route("/api/audios", methods=["GET"])
def api_audios():
    itens = []

    with lock:
        snapshot = [
            (audio_id, dict(info))
            for audio_id, info in audios.items()
        ]

    for audio_id, info in snapshot:
        caminho = info.get("arquivo")
        if not caminho or not os.path.exists(caminho):
            continue

        criado = float(info.get("criado") or 0)
        titulo = str(info.get("titulo_galeria") or "").strip()

        if not titulo:
            titulo = "Menu da foto" if info.get("menu") else "Áudio"

        itens.append({
            "id": audio_id,
            "titulo": titulo,
            "tipo": info.get("tipo_galeria", "audio"),
            "hora": datetime.fromtimestamp(criado).strftime("%d/%m/%Y %H:%M:%S") if criado else "",
            "criado": criado,
            "recebido": bool(info.get("recebido")),
            "tamanho": os.path.getsize(caminho),
            "tamanho_formatado": _formatar_tamanho_audio(os.path.getsize(caminho)),
            "url": f"/api/audios/{audio_id}/arquivo"
        })

    itens.sort(key=lambda item: item["criado"], reverse=True)
    return jsonify({"ok": True, "audios": itens})


@app.route("/api/audios/<audio_id>/arquivo", methods=["GET"])
def ouvir_audio_galeria(audio_id):
    with lock:
        info = dict(audios.get(audio_id) or {})

    caminho = info.get("arquivo")
    if not caminho or not os.path.exists(caminho):
        return jsonify({"erro": "Áudio não encontrado."}), 404

    return send_file(
        caminho,
        mimetype="audio/wav",
        conditional=True,
        download_name=os.path.basename(caminho)
    )


@app.route("/api/audios/<audio_id>", methods=["DELETE"])
def excluir_audio_galeria(audio_id):
    with lock:
        info = dict(audios.get(audio_id) or {})

    if not info:
        return jsonify({"erro": "Áudio não encontrado."}), 404

    # Não apaga enquanto a ESP32 ainda pode precisar baixar o WAV.
    if not info.get("recebido"):
        return jsonify({
            "erro": "A ESP32 ainda não confirmou o recebimento deste áudio. Aguarde antes de excluir."
        }), 409

    caminho = info.get("arquivo")
    try:
        if caminho and os.path.exists(caminho):
            os.remove(caminho)
    except Exception as erro:
        return jsonify({"erro": f"Falha ao apagar o arquivo: {erro}"}), 500

    with lock:
        audios.pop(audio_id, None)

    adicionar_log_esp32("INFO", f"Áudio {audio_id} excluído da galeria do servidor.")
    return jsonify({"ok": True, "audio_id": audio_id})


@app.route("/api/audios", methods=["DELETE"])
def excluir_todos_audios_galeria():
    apagados = 0
    preservados = 0

    with lock:
        snapshot = [
            (audio_id, dict(info))
            for audio_id, info in audios.items()
        ]

    for audio_id, info in snapshot:
        # Preserva qualquer áudio que ainda não foi confirmado pela ESP32.
        if not info.get("recebido"):
            preservados += 1
            continue

        caminho = info.get("arquivo")
        try:
            if caminho and os.path.exists(caminho):
                os.remove(caminho)
            with lock:
                audios.pop(audio_id, None)
            apagados += 1
        except Exception:
            preservados += 1

    adicionar_log_esp32(
        "INFO",
        f"Limpeza da galeria de áudios: {apagados} apagado(s), {preservados} preservado(s)."
    )
    return jsonify({
        "ok": True,
        "apagados": apagados,
        "preservados": preservados
    })


# =========================================================
# GALERIA DE MATERIAIS DA IA
# Os arquivos ficam armazenados na API de arquivos da OpenAI.
# O prefixo identifica somente os materiais desta galeria.
# =========================================================

def _nome_material_exibicao(nome_api):
    nome_api = str(nome_api or "")
    if nome_api.startswith(MATERIAL_BASE_PREFIXO):
        return nome_api[len(MATERIAL_BASE_PREFIXO):]
    return nome_api

def _listar_materiais_openai():
    if openai_client is None:
        return []
    itens=[]
    pagina=openai_client.files.list(limit=100)
    while True:
        for arq in pagina.data:
            nome_api=str(getattr(arq,"filename","") or "")
            if nome_api.startswith(MATERIAL_BASE_PREFIXO):
                itens.append({
                    "file_id": arq.id,
                    "nome": _nome_material_exibicao(nome_api),
                    "ativo": arq.id == material_base_file_id,
                    "criado": getattr(arq,"created_at",None)
                })
        if not getattr(pagina,"has_more",False):
            break
        ultimo=pagina.data[-1].id if pagina.data else None
        if not ultimo: break
        pagina=openai_client.files.list(limit=100, after=ultimo)
    itens.sort(key=lambda x: x.get("criado") or 0, reverse=True)
    return itens

@app.route("/material-base", methods=["POST"])
def enviar_material_base():
    global material_base_file_id, material_base_nome
    if openai_client is None:
        return jsonify({"erro":"OPENAI_API_KEY ausente."}),500
    if "arquivo" not in request.files:
        return jsonify({"erro":"Nenhum arquivo recebido."}),400
    recebido=request.files["arquivo"]
    nome=secure_filename(recebido.filename or "")
    if not nome:
        return jsonify({"erro":"Nome de arquivo inválido."}),400
    extensao=os.path.splitext(nome)[1].lower()
    if extensao not in {".pdf",".txt",".md",".doc",".docx"}:
        return jsonify({"erro":"Use PDF, TXT, MD, DOC ou DOCX."}),400
    # O nome temporário vira o filename remoto e permite reconstruir a galeria após restart do Render.
    caminho=os.path.join(AUDIO_DIR, MATERIAL_BASE_PREFIXO + nome)
    recebido.save(caminho)
    try:
        with open(caminho,"rb") as arquivo:
            enviado=openai_client.files.create(file=arquivo,purpose="user_data")
        material_base_file_id=enviado.id
        material_base_nome=nome
        adicionar_log_esp32("OK",f"Material adicionado e ativado: {nome}.")
        return jsonify({"ok":True,"nome":nome,"file_id":enviado.id})
    except Exception as erro:
        adicionar_log_esp32("ERRO",f"Falha ao enviar material-base: {erro}")
        return jsonify({"erro":"Falha ao enviar o material-base para a IA."}),500
    finally:
        try: os.remove(caminho)
        except Exception: pass

@app.route("/api/materiais", methods=["GET"])
def api_materiais():
    try:
        return jsonify({"ok":True,"materiais":_listar_materiais_openai()})
    except Exception as erro:
        return jsonify({"erro":f"Falha ao listar materiais: {erro}"}),500

@app.route("/material-base/ativar", methods=["POST"])
def ativar_material_base():
    global material_base_file_id, material_base_nome
    dados=request.get_json(silent=True) or {}
    file_id=str(dados.get("file_id","")).strip()
    if not file_id:
        return jsonify({"erro":"Material inválido."}),400
    try:
        materiais=_listar_materiais_openai()
        escolhido=next((m for m in materiais if m["file_id"]==file_id),None)
        if not escolhido:
            return jsonify({"erro":"Material não encontrado na galeria."}),404
        material_base_file_id=file_id
        material_base_nome=escolhido["nome"]
        adicionar_log_esp32("OK",f"Material ativo: {material_base_nome}.")
        return jsonify({"ok":True,"nome":material_base_nome,"file_id":file_id})
    except Exception as erro:
        return jsonify({"erro":f"Falha ao ativar material: {erro}"}),500

@app.route("/material-base/desativar", methods=["POST"])
def desativar_material_base():
    global material_base_file_id, material_base_nome
    material_base_file_id=None
    material_base_nome=None
    adicionar_log_esp32("INFO","Material-base desativado; IA resolverá sem material de referência.")
    return jsonify({"ok":True})

@app.route("/material-base/<file_id>", methods=["DELETE"])
def excluir_material_base(file_id):
    global material_base_file_id, material_base_nome
    try:
        materiais=_listar_materiais_openai()
        escolhido=next((m for m in materiais if m["file_id"]==file_id),None)
        if not escolhido:
            return jsonify({"erro":"Material não encontrado na galeria."}),404
        openai_client.files.delete(file_id)
        if material_base_file_id==file_id:
            material_base_file_id=None
            material_base_nome=None
        adicionar_log_esp32("INFO",f"Material excluído: {escolhido['nome']}.")
        return jsonify({"ok":True,"nome":escolhido["nome"]})
    except Exception as erro:
        return jsonify({"erro":f"Falha ao excluir material: {erro}"}),500

@app.route("/material-base/status", methods=["GET"])
def status_material_base():
    return jsonify({"ativo":bool(material_base_file_id),"nome":material_base_nome,"file_id":material_base_file_id})


# =========================================================
# UPLOAD MANUAL -> /downloads DA ESP32
# =========================================================

@app.route("/upload-para-esp", methods=["POST"])
def upload_para_esp():
    global esp_ws

    if "arquivo" not in request.files:
        return jsonify({"erro": "Nenhum arquivo selecionado."}), 400

    if not esp_esta_online():
        return jsonify({"erro": "ESP32 está desconectada."}), 503

    recebido = request.files["arquivo"]
    nome = secure_filename(recebido.filename or "")

    if not nome:
        return jsonify({"erro": "Nome de arquivo inválido."}), 400

    arquivo_id = uuid.uuid4().hex[:12]
    caminho = os.path.join(AUDIO_DIR, "sd_" + arquivo_id + "_" + nome)
    recebido.save(caminho)

    if not os.path.exists(caminho) or os.path.getsize(caminho) <= 0:
        return jsonify({"erro": "Arquivo vazio ou não foi salvo no servidor."}), 400

    with lock:
        arquivos_sd[arquivo_id] = {
            "arquivo": caminho,
            "nome": nome,
            "salvo": False,
            "criado": time.time()
        }
        socket_atual = esp_ws

    if socket_atual is None:
        return jsonify({"erro": "Canal da ESP32 não está disponível."}), 503

    comando = f"ARQUIVO_SD|{arquivo_id}|{nome}"

    try:
        socket_atual.send(comando)
        adicionar_log_esp32(
            "INFO",
            f"Upload solicitado para /downloads/{nome} ({os.path.getsize(caminho)} bytes)."
        )
    except Exception as erro:
        return jsonify({"erro": f"Falha ao avisar a ESP32: {erro}"}), 500

    return jsonify({
        "ok": True,
        "arquivo_id": arquivo_id,
        "nome": nome,
        "tamanho": os.path.getsize(caminho)
    })


@app.route("/arquivo-esp/<arquivo_id>", methods=["GET"])
def baixar_arquivo_esp(arquivo_id):
    with lock:
        dados = arquivos_sd.get(arquivo_id)

    if dados is None:
        return jsonify({"erro": "Arquivo não encontrado."}), 404

    caminho = dados["arquivo"]
    if not os.path.exists(caminho):
        return jsonify({"erro": "Arquivo não existe mais no servidor."}), 404

    return send_file(
        caminho,
        as_attachment=False,
        download_name=dados["nome"]
    )


@app.route("/arquivo-esp-status/<arquivo_id>", methods=["GET"])
def status_arquivo_esp(arquivo_id):
    with lock:
        dados = arquivos_sd.get(arquivo_id)
        if dados is None:
            return jsonify({"salvo": False, "erro": "Arquivo não encontrado."}), 404
        return jsonify({
            "salvo": bool(dados.get("salvo", False)),
            "nome": dados.get("nome", "")
        })


# =========================================================
# DOWNLOAD DO WAV
# =========================================================

def registrar_progresso_download(audio_id, dados, resposta, tamanho):
    global download_audio_atual
    if request.method != "GET" or resposta.status_code not in (200, 206) or tamanho <= 0:
        return
    if resposta.status_code == 206:
        try:
            unidade, faixa = resposta.headers["Content-Range"].split(" ", 1)
            limites, total = faixa.split("/")
            inicio, fim = map(int, limites.split("-"))
            if unidade != "bytes" or int(total) != tamanho or not 0 <= inicio <= fim < tamanho:
                return
        except (KeyError, ValueError):
            return
    else:
        inicio, fim = 0, tamanho - 1
    agora = time.monotonic()
    with lock:
        if audios.get(audio_id) is not dados or dados.get("cancelado_reset"):
            return
        p = dados.get("progresso_download")
        if p is None or p["total"] != tamanho or dados.get("recebido"):
            p = {"total": tamanho, "faixas": [], "inicio": agora, "ultimo": agora,
                 "bytes": 0, "retomadas": 0, "fim": None, "falha": False}
            dados["progresso_download"] = p
        elif agora - p["ultimo"] >= 30 or p["falha"]:
            p["retomadas"] += 1
        p["falha"] = False
        p["ultimo"] = agora
        faixas = []
        for a, b in sorted(p["faixas"] + [(inicio, fim)]):
            if faixas and a <= faixas[-1][1] + 1:
                faixas[-1] = (faixas[-1][0], max(b, faixas[-1][1]))
            else:
                faixas.append((a, b))
        p["faixas"] = faixas
        p["bytes"] = sum(b - a + 1 for a, b in faixas)
        download_audio_atual = audio_id


@app.route("/api/progresso-download-audio")
def api_progresso_download_audio():
    with lock:
        dados = audios.get(download_audio_atual)
        if not dados or dados.get("cancelado_reset") or not dados.get("progresso_download"):
            return jsonify(estado="aguardando")
        p = dados["progresso_download"]
        agora = time.monotonic()
        confirmado = bool(dados.get("recebido"))
        decorrido = max(0, (p["fim"] or agora) - p["inicio"])
        enviados = p["total"] if confirmado else p["bytes"]
        estado = ("confirmado" if confirmado else "interrompido" if p["falha"] or agora - p["ultimo"] >= 30
                  else "confirmando" if enviados == p["total"] else "baixando")
        return jsonify(estado=estado, audio_id=download_audio_atual, bytes=enviados,
                       total=p["total"], porcentagem=round(100 * enviados / p["total"], 1),
                       velocidade=p["bytes"] / max(1, p["ultimo"] - p["inicio"]),
                       segundos=int(decorrido), retomadas=p["retomadas"])


@app.route("/audio/<audio_id>", methods=["GET"])
def baixar_audio(audio_id):

    with lock:
        dados = audios.get(audio_id)

    if dados is None or dados.get("cancelado_reset"):

        return jsonify({
            "erro": "Áudio não encontrado ou cancelado pelo reset."
        }), 404

    caminho = dados["arquivo"]

    if not os.path.exists(caminho):

        return jsonify({
            "erro": "Arquivo não existe."
        }), 404

    # Flask/Werkzeug suporta Range (206) e Content-Range com conditional=True.
    # O ESP32 solicita blocos de tamanho limitado e pode retomar apos queda.
    tamanho = os.path.getsize(caminho)
    faixa = request.headers.get("Range", "")
    print(f">>> DOWNLOAD WAV {audio_id}: {faixa or 'completo'} / {tamanho} bytes", flush=True)

    # O watchdog conta inatividade entre blocos, nao duracao total do download.
    with lock:
        estado_atual = str(status_ia.get("estado", "")).upper()
        if estado_atual in ESTADOS_ESP_COM_TIMEOUT:
            status_ia["estado"] = "BAIXANDO_AUDIO"
            status_ia["titulo"] = "⬇️ BAIXANDO ÁUDIO"
            status_ia["detalhe"] = f"ESP32 recebendo WAV {audio_id} em blocos."
            status_ia["inicio"] = time.time()

    resposta = send_file(
        caminho,
        mimetype="audio/wav",
        as_attachment=False,
        download_name="audio.wav",
        conditional=True,
        etag=True,
    )
    resposta.headers["Accept-Ranges"] = "bytes"
    resposta.headers["Cache-Control"] = "no-store"
    registrar_progresso_download(audio_id, dados, resposta, tamanho)
    return resposta


# =========================================================
# RECUPERACAO AUTOMATICA DE AUDIO
# A ESP32 chama este endpoint quando o download/gravacao falha.
# O servidor NAO chama a IA novamente: reenvia o mesmo WAV pronto.
# =========================================================

@app.route("/audio-download-erro/<audio_id>", methods=["GET"])
def audio_download_erro(audio_id):
    global esp_ws, aguardando_resposta_menu

    with lock:
        dados = audios.get(audio_id)
        socket_atual = esp_ws

        if dados is None:
            # ID antigo do SD: nao prender o status global nem tentar reenviar.
            pass
        else:
            caminho = dados.get("arquivo")
            eh_menu = bool(dados.get("menu", False))
            tentativas = int(dados.get("tentativas_recuperacao", 0)) + 1
            dados["tentativas_recuperacao"] = tentativas
            dados["recebido"] = False
            if dados.get("progresso_download"):
                dados["progresso_download"]["falha"] = True
                dados["progresso_download"]["fim"] = None

    if dados is None or dados.get("cancelado_reset"):
        adicionar_log_esp32("AVISO", f"Recuperacao ignorada: audio antigo/inexistente {audio_id}.")
        return jsonify({"ok": False, "erro": "Audio antigo nao encontrado; descarte a pendencia no SD."}), 404

    if not caminho or not os.path.exists(caminho):
        adicionar_log_esp32(
            "ERRO",
            f"Falha no áudio {audio_id}: WAV não existe mais no disco do servidor."
        )
        atualizar_status_ia(
            "ERRO_AUDIO",
            "🔴 WAV NÃO ENCONTRADO",
            "Não foi possível reenviar o último áudio porque o arquivo WAV não existe mais."
        )
        return jsonify({"ok": False, "erro": "Arquivo WAV não existe."}), 404

    # Evita loop infinito caso exista problema persistente de rede/SD.
    if tentativas > 2:
        adicionar_log_esp32(
            "ERRO",
            f"Áudio {audio_id} falhou novamente. Limite de 2 reenvios automáticos atingido."
        )
        atualizar_status_ia(
            "ERRO_AUDIO",
            "🔴 ÁUDIO FALHOU NOVAMENTE",
            "O mesmo áudio já foi reenviado duas vezes. Verifique a rede ou o cartão SD antes de tentar novamente."
        )
        return jsonify({
            "ok": False,
            "erro": "Limite de reenvios automáticos atingido.",
            "tentativas": tentativas - 1
        }), 409

    if socket_atual is None or not esp_esta_online():
        adicionar_log_esp32(
            "ERRO",
            f"Não foi possível reenviar {audio_id}: ESP32 desconectada."
        )
        atualizar_status_ia(
            "ERRO_AUDIO",
            "🔴 ESP32 DESCONECTADA",
            "O áudio falhou, mas não posso reenviá-lo enquanto a ESP32 estiver desconectada."
        )
        return jsonify({"ok": False, "erro": "ESP32 desconectada."}), 503

    comando = ("NOVO_AUDIO_MENU|" if eh_menu else "NOVO_AUDIO|") + audio_id

    try:
        atualizar_status_ia(
            "REENVIANDO_AUDIO",
            "🟠 REENVIANDO ÚLTIMO ÁUDIO...",
            f"A ESP32 informou falha no download/gravação. Estou reenviando o mesmo WAV. Tentativa {tentativas} de 2."
        )
        adicionar_log_esp32(
            "AVISO",
            f"Falha no áudio {audio_id}. Reenviando automaticamente o mesmo WAV; tentativa {tentativas} de 2."
        )

        socket_atual.send(comando)

        # Se era um áudio com opções, o menu continua válido.
        if eh_menu:
            with lock:
                aguardando_resposta_menu = True
                global menu_audio_ativo
                menu_audio_ativo = audio_id

        adicionar_log_esp32(
            "INFO",
            f"Comando de recuperação enviado à ESP32: {comando}"
        )

        return jsonify({
            "ok": True,
            "audio_id": audio_id,
            "reenviado": True,
            "menu": eh_menu,
            "tentativa": tentativas,
            "comando": comando
        })

    except Exception as erro:
        adicionar_log_esp32(
            "ERRO",
            f"Falha ao reenviar o áudio {audio_id}: {erro}"
        )
        atualizar_status_ia(
            "ERRO_AUDIO",
            "🔴 FALHA AO REENVIAR ÁUDIO",
            "O servidor tentou repetir o último comando, mas não conseguiu enviá-lo à ESP32."
        )
        return jsonify({"ok": False, "erro": "Falha ao reenviar áudio."}), 500


# =========================================================
# STATUS DO ÁUDIO
# =========================================================

@app.route("/audio-status/<audio_id>")
def audio_status(audio_id):

    with lock:
        dados = audios.get(audio_id)

    if dados is None:

        return jsonify({
            "recebido": False
        })

    return jsonify({
        "recebido": dados["recebido"]
    })




# =========================================================
# LOGS ESP32
# =========================================================

@app.route("/api/logs", methods=["GET"])
def api_logs():
    with lock:
        itens = list(reversed(logs_esp32))

    return jsonify({
        "ok": True,
        "quantidade": len(itens),
        "logs": itens
    })


@app.route("/api/logs", methods=["DELETE"])
def limpar_logs():
    with lock:
        logs_esp32.clear()

    return jsonify({
        "ok": True
    })

# =========================================================
# TIRAR FOTO
# =========================================================

@app.route("/reset-limpo", methods=["POST"])
def reset_limpo_esp32():
    global esp_ws, reset_geracao, reset_pendente
    global aguardando_resposta_menu, foto_sessao_atual, nome_foto_sessao_atual
    global quantidade_exercicios_sessao, gabarito_rapido_disponivel
    global texto_ultimo_gabarito, indice_audio_atual, id_audio_atual

    # Reset prioritario: nao depende do estado OCUPADO, do audio ou do WebSocket.
    # Preserva as galerias e os arquivos no disco.
    with lock:
        reset_geracao += 1
        reset_pendente = True
        aguardando_resposta_menu = False
        exercicios_atuais.clear()
        foto_sessao_atual = None
        nome_foto_sessao_atual = None
        quantidade_exercicios_sessao = 0
        gabarito_rapido_disponivel = False
        texto_ultimo_gabarito = None
        audios_exercicios_sessao.clear()
        indice_audio_atual = 0
        id_audio_atual = None
        # Impede que o firmware baixe novamente WAVs de sessoes anteriores.
        for item in audios.values():
            item["cancelado_reset"] = True
        socket_atual = esp_ws

    atualizar_status_ia("AGUARDANDO", "⚪ IA AGUARDANDO", "Reset limpo: sessao e audios pendentes cancelados.")
    adicionar_log_esp32("AVISO", "RESET LIMPO: sessao limpa; audios antigos bloqueados.")

    if socket_atual is not None:
        try:
            socket_atual.send("RESET_LIMPO")
            with lock:
                reset_pendente = False
            adicionar_log_esp32("AVISO", "RESET_LIMPO enviado; aguardando reinicio/reconexao.")
            return jsonify({"ok": True, "comando": "RESET_LIMPO", "pendente": True})
        except Exception as erro:
            adicionar_log_esp32("AVISO", f"ESP32 sem resposta ao reset; comando pendente para reconexao: {erro}")

    return jsonify({"ok": True, "comando": "RESET_LIMPO", "pendente": True,
                    "aviso": "Servidor limpo; ESP32 recebera reset quando reconectar."})


@app.route("/tirar-foto", methods=["POST"])
def tirar_foto():

    global esp_ws

    if not esp_esta_online():
        return jsonify({
            "erro": "ESP32 está desconectada."
        }), 503

    with lock:
        socket_atual = esp_ws

    if socket_atual is None:
        return jsonify({
            "erro": "Canal da ESP32 não está disponível."
        }), 503

    try:
        # Compatível com o código da ESP32 preparado anteriormente.
        socket_atual.send("TIRAR_FOTO")

        print(
            "SERVIDOR -> ESP32: TIRAR_FOTO",
            flush=True
        )
        adicionar_log_esp32("INFO", "Comando TIRAR_FOTO enviado para a ESP32.")

    except Exception as erro:

        print(
            "ERRO AO ENVIAR TIRAR_FOTO:",
            erro,
            flush=True
        )

        return jsonify({
            "erro": "Falha ao enviar comando para ESP32."
        }), 500

    return jsonify({
        "ok": True,
        "comando": "TIRAR_FOTO"
    })





# =========================================================
# IA -> VOZ -> WAV -> ESP32
# Reutiliza exatamente o protocolo NOVO_AUDIO|ID já existente.
# =========================================================

def quantidade_por_extenso(numero):
    nomes = {
        1: "uma", 2: "duas", 3: "três", 4: "quatro", 5: "cinco",
        6: "seis", 7: "sete", 8: "oito", 9: "nove", 10: "dez"
    }
    return nomes.get(numero, str(numero))


def opcoes_menu(exercicios, incluir_gabarito=False, atual=0):
    """Mapeamento falado e recebido: 1 repete, 2+ seleciona outro item."""
    itens = [("exercicio", i, str(ex.get("numero", i)).strip())
             for i, ex in enumerate(exercicios, 1)]
    if incluir_gabarito:
        itens.append(("gabarito", -1, "gabarito rápido"))
    if atual:
        itens = [item for item in itens if item[1] != atual]
    return itens


def texto_menu_exercicios(exercicios, incluir_gabarito=False, repetir_gabarito=False, atual=0):
    partes = []
    if atual:
        nome = ("gabarito rápido" if atual == -1
                else f"exercício {exercicios[atual - 1].get('numero', atual)}")
        partes.append(f"Um clique para ouvir novamente o {nome}.")
    inicio = 2 if atual else 1
    for posicao, (tipo, indice, numero) in enumerate(
            opcoes_menu(exercicios, incluir_gabarito, atual), start=inicio):
        destino = numero if tipo == "gabarito" else f"exercício {numero}"
        partes.append(f"{quantidade_por_extenso(posicao).capitalize()} "
                      f"{'clique' if posicao == 1 else 'cliques'} para o {destino}.")
    partes.append("Para encerrar, não aperte o botão durante quinze segundos.")
    return " ".join(partes)


def reenviar_audio_da_sessao(audio_id):
    """Reaproveita WAV e ID já existentes, sem consultar IA/TTS."""
    global aguardando_resposta_menu
    with lock:
        dados = audios.get(audio_id)
        if dados is None or dados.get("cancelado_reset"):
            return False
        socket = esp_ws
    if not dados or not os.path.isfile(dados.get("arquivo", "")) or socket is None:
        return False
    try:
        with lock:
            global menu_audio_ativo
            menu_audio_ativo = audio_id
            aguardando_resposta_menu = True
        socket.send("NOVO_AUDIO_MENU|" + audio_id)
        atualizar_status_ia("AUDIO_ENVIADO", "📤 REPETINDO EXERCÍCIO", "Reutilizando WAV anterior da sessão.")
        adicionar_log_esp32("OK", f"Reutilizando WAV {audio_id}; sem IA nem TTS.")
        return True
    except Exception as erro:
        adicionar_log_esp32("ERRO", f"Falha repetindo WAV {audio_id}: {erro}")
        return False


def pronunciar_setas(texto):
    """Converte apenas setas explícitas, sem modificar vetores ou prosa."""
    import re
    mapa = {
        '→': 'seta pra direita', '⇒': 'seta dupla pra direita',
        '←': 'seta pra esquerda', '⇐': 'seta dupla pra esquerda',
        '↔': 'seta pros dois lados', '⇔': 'seta dupla pros dois lados',
        r'\rightarrow': 'seta pra direita', r'\to': 'seta pra direita',
        r'\Rightarrow': 'seta dupla pra direita', r'\implies': 'seta dupla pra direita',
        r'\leftarrow': 'seta pra esquerda', r'\Leftarrow': 'seta dupla pra esquerda',
        r'\leftrightarrow': 'seta pros dois lados', r'\Leftrightarrow': 'seta dupla pros dois lados',
        r'\iff': 'seta dupla pros dois lados',
        r'\longrightarrow': 'seta pra direita', r'\Longrightarrow': 'seta dupla pra direita',
        r'\longleftarrow': 'seta pra esquerda', r'\Longleftarrow': 'seta dupla pra esquerda',
        r'\longleftrightarrow': 'seta pros dois lados', r'\Longleftrightarrow': 'seta dupla pros dois lados',
        '->': 'seta pra direita', '=>': 'seta dupla pra direita', '<-': 'seta pra esquerda',
        '<=>': 'seta dupla pros dois lados', '<->': 'seta pros dois lados',
    }
    padrao = '|'.join(re.escape(k) + (r'(?![A-Za-z])' if k.startswith('\\') else '') for k in sorted(mapa, key=len, reverse=True))
    return re.sub(padrao, lambda m: ' ' + mapa[m.group()] + ' ', str(texto or ''))


def preparar_texto_para_tts(texto):
    """Evita pronuncias ruins de diferenciais matematicos no TTS."""
    import re
    texto = pronunciar_setas(texto)
    # Dê di identifica o diferencial comum; dél fica reservado ao símbolo ∂.
    # Nao alterar a escrita matematica da resolucao, apenas o texto para voz.
    for variavel, falado in (("theta", "teta"), ("teta", "teta"), ("θ", "teta"),
                            ("x", "xis"), ("y", "ípsilon"), ("z", "zê"), ("r", "érre"),
                            ("t", "tê"), ("u", "u"), ("v", "vê")):
        texto = re.sub(r'(?<![A-Za-z])d\s*' + re.escape(variavel) + r'(?![A-Za-z])',
                       'dê di ' + falado, texto, flags=re.IGNORECASE)
    return texto


def dividir_texto_tts(texto):
    # Limite conservador por chamada, inclusive para caracteres UTF-8.
    partes = []
    restante = texto.strip()
    while restante:
        limite = min(len(restante), 1800)
        while len(restante[:limite].encode("utf-8")) > 1800:
            limite -= 1
        if limite < len(restante):
            corte = max(restante.rfind(" ", 0, limite + 1), restante.rfind("\n", 0, limite + 1))
            if corte > 0:
                limite = corte
        partes.append(restante[:limite].strip())
        restante = restante[limite:].lstrip()
    return partes


def inserir_pausas_passos(texto):
    import re
    # Reconhece o anuncio falado mesmo quando a IA omite os marcadores.
    numeros = r"(?:\d+|zero|um|uma|dois|duas|três|tres|quatro|cinco|seis|sete|oito|nove|dez|onze|doze|treze|catorze|quatorze|quinze|dezesseis|dezessete|dezoito|dezenove|vinte|primeiro|segundo|terceiro|quarto|quinto|sexto|sétimo|oitavo|nono|décimo)"
    padrao = r"(?i)\bpasso\s+" + numeros + r"\b"
    def ajustar(m):
        numero = m.group(0)
        titulo = m.group(1).strip(" \t:.,;—–-…")
        titulo = re.sub(r'\[PAUSA_PASSO(?:_NUMERO|_TITULO)?\]', '', titulo, flags=re.I).strip(" \t:.,;—–-…")
        cabecalho = re.match(padrao, numero).group(0)
        return cabecalho + '... [PAUSA_PASSO_NUMERO] ' + (titulo + '... [PAUSA_PASSO_TITULO] ' if titulo else '')
    # Linha de baixo / Escrever delimitam o titulo conforme o protocolo de narracao.
    return re.sub(padrao + r'([^\n]*?)(?=\b(?:linha de baixo|escrever|passo\s+' + numeros + r')\b|\n|$)', ajustar, texto)


def dividir_narracao_com_pausas(texto):
    import re
    partes = []
    for bloco in re.split(r'(\[PAUSA_PASSO(?:_NUMERO|_TITULO)?\])', texto, flags=re.I):
        marcador = bloco.upper()
        if marcador == '[PAUSA_PASSO_NUMERO]':
            partes.append(1)
        elif marcador in ('[PAUSA_PASSO_TITULO]', '[PAUSA_PASSO]'):
            partes.append(2)
        else:
            partes.extend(dividir_texto_tts(bloco.rstrip().rstrip(".…")))
    return partes



def dividir_narracao_com_ditado(texto):
    """Retorna pares (fala ou silencio em segundos, fator de velocidade)."""
    import re
    partes = []
    for i, bloco in enumerate(re.split(r'\[DITADO_INICIO\](.*?)\[DITADO_FIM\]', texto, flags=re.I | re.S)):
        if i % 2 == 0:
            partes.extend((parte, 1.0) for parte in dividir_narracao_com_pausas(bloco))
            continue
        palavras = bloco.split()
        if not palavras:
            continue
        partes.append((2, 1.0))  # depois do comando Escrever
        # Blocos equilibrados de 3 a 5 palavras (salvo textos menores).
        quantidade = (len(palavras) + 4) // 5
        base, sobra = divmod(len(palavras), quantidade)
        inicio = 0
        for j in range(quantidade):
            tamanho = base + (j < sobra)
            partes.append((' '.join(palavras[inicio:inicio+tamanho]), 0.7))
            inicio += tamanho
            partes.append((3, 1.0))  # silencio real, inclusive antes da proxima linha
    return partes


def gerar_wav_tts(texto, destino, velocidade=1.0, progresso=None, texto_menu_final=None, velocidade_menu=1.0):
    import tempfile
    import wave
    partes = [(parte, velocidade, fator) for parte, fator in dividir_narracao_com_ditado(texto)]
    if texto_menu_final:
        partes.extend((parte, velocidade_menu, 1.0) for parte in dividir_texto_tts(texto_menu_final))
    if not partes:
        raise ValueError("Narração vazia")
    filtro = filtro_volume_audio()
    try:
        with tempfile.TemporaryDirectory(dir=AUDIO_DIR) as pasta:
            with wave.open(destino, "wb") as final:
                final.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                for indice, (parte, velocidade_trecho, fator) in enumerate(partes, 1):
                    if progresso:
                        progresso(indice, len(partes))
                    if isinstance(parte, int):
                        final.writeframes(b"\x00" * (16000 * parte))  # silencio PCM em segundos
                        continue
                    mp3 = os.path.join(pasta, "parte.mp3")
                    wav = os.path.join(pasta, "parte.wav")
                    fala = openai_client.audio.speech.create(model=OPENAI_TTS_MODEL,
                        voice=OPENAI_TTS_VOICE, input=parte, response_format="mp3", speed=velocidade_trecho)
                    fala.stream_to_file(mp3)
                    subprocess.run([FFMPEG, "-y", "-i", mp3, "-vn", "-af", filtro + (",atempo=0.7" if fator == 0.7 else ""),
                        "-acodec", "pcm_s16le", "-ar", "8000", "-ac", "1", wav],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=True)
                    with wave.open(wav, "rb") as trecho:
                        final.writeframes(trecho.readframes(trecho.getnframes()))
    except Exception:
        if os.path.exists(destino):
            os.remove(destino)
        raise


def criar_e_enviar_audio_ia(texto, menu=False, velocidade=1.0, resolucao=False, texto_menu_final=None, velocidade_menu=1.0):
    global esp_ws, aguardando_resposta_menu
    with lock:
        geracao_inicio = reset_geracao

    texto = (texto or "").strip()
    texto = preparar_texto_para_tts(texto)
    if not texto:
        adicionar_log_esp32("ERRO", "IA retornou texto vazio; áudio não criado.")
        return False

    if openai_client is None:
        adicionar_log_esp32("ERRO", "OPENAI_API_KEY ausente; áudio da IA não criado.")
        return False

    if not esp_esta_online():
        adicionar_log_esp32("ERRO", "ESP32 offline; áudio da IA não enviado.")
        return False

    audio_id = uuid.uuid4().hex[:12]
    caminho_mp3 = os.path.join(AUDIO_DIR, audio_id + "_ia.mp3")
    caminho_wav = os.path.join(AUDIO_DIR, audio_id + ".wav")

    try:
        atualizar_status_ia("CRIANDO_AUDIO", "🟠 CRIANDO ÁUDIO...", "A resposta da IA está pronta. Agora estou transformando o texto em voz.")
        adicionar_log_esp32("INFO", "Criando voz da resposta da IA...")

        def progresso(indice, total):
            adicionar_log_esp32("INFO", f"Criando áudio da IA: parte {indice}/{total}.")
        gerar_wav_tts(texto, caminho_wav, velocidade_efetiva(velocidade) if resolucao else velocidade, progresso,
                      preparar_texto_para_tts(texto_menu_final) if texto_menu_final else None, velocidade_menu)

        tamanho_wav = os.path.getsize(caminho_wav)

        with lock:
            if geracao_inicio != reset_geracao:
                adicionar_log_esp32("AVISO", "Audio antigo descartado apos RESET LIMPO.")
                return False
            audios[audio_id] = {
                "arquivo": caminho_wav,
                "recebido": False,
                "criado": time.time(),
                "menu": bool(menu),
                "tipo_galeria": (
                    "resolucao" if resolucao
                    else ("menu" if menu else "ia")
                ),
                "titulo_galeria": (
                    "Resolução de exercício"
                    if resolucao
                    else ("Menu da foto" if menu else "Resposta da IA")
                ),
                "tentativas_recuperacao": 0
            }
            socket_atual = esp_ws

        if socket_atual is None:
            adicionar_log_esp32("ERRO", "WebSocket da ESP32 indisponível para áudio da IA.")
            return False

        with lock:
            if geracao_inicio != reset_geracao:
                audios[audio_id]["cancelado_reset"] = True
                return False
        comando = ("NOVO_AUDIO_MENU|" if menu else "NOVO_AUDIO|") + audio_id
        print(f">>> WS PARA ESP32: {comando} <<<", flush=True)
        if menu:
            with lock:
                global menu_audio_ativo
                menu_audio_ativo = audio_id
                aguardando_resposta_menu = True
        socket_atual.send(comando)

        print("================================", flush=True)
        print(">>> AUDIO DA IA PRONTO <<<", flush=True)
        print("ID:", audio_id, flush=True)
        print("WAV:", caminho_wav, flush=True)
        print("TAMANHO:", tamanho_wav, "bytes", flush=True)
        print("FORMATO: PCM 16-bit / 8000 Hz / mono", flush=True)
        print("SERVIDOR -> ESP32:", comando, flush=True)
        print("================================", flush=True)

        adicionar_log_esp32(
            "OK",
            f"Áudio da IA criado e enviado à ESP32: {audio_id} ({tamanho_wav} bytes)."
        )
        atualizar_status_ia(
            "AUDIO_ENVIADO",
            "📤 ÁUDIO ENVIADO PARA ESP32",
            "O áudio está pronto e a ESP32 foi avisada para baixar e reproduzir."
        )

        # A ESP sempre contará 15 s. O servidor só aceita a resposta
        # quando este áudio realmente contém um menu.
        if menu:
            with lock:
                aguardando_resposta_menu = True

        return audio_id

    except Exception as erro:
        print(">>> ERRO CRIANDO/ENVIANDO AUDIO DA IA:", repr(erro), flush=True)
        adicionar_log_esp32("ERRO", f"Falha no áudio da IA: {erro}")
        atualizar_status_ia("ERRO", "🔴 ERRO AO CRIAR ÁUDIO", "Falha durante a criação ou envio do áudio. Consulte os logs.")
        return False



# Mesma instrução de narração usada na ESP32 e no laboratório web.
PROMPT_DITADO_EXERCICIO = (
    "Leia literalmente a resolução matemática do exercício {numero}, respeitando exatamente "
    "os símbolos, a ordem visual e as quebras de linha. Não explique, não recalcule e não "
    "invente passos. Fale os títulos das seções, como Rotacional e Divergente. "
    "A cada nova linha de expressão matemática diga exatamente: Linha de baixo. "
    "Nunca diga Pula linha nem Próxima linha. "
    "Leia TODOS os sinais explicitamente: + = sinal mais; − ou - = sinal menos; "
    "= = sinal de igual; × = sinal de multiplicação vetorial quando for entre vetores, "
    "caso contrário sinal de multiplicação; · = sinal de multiplicação escalar entre vetores; "
    "÷ = sinal de divisão. Não omita sinais dentro de parênteses, frações ou resultados. "
    "Pronuncie ∂ como dél, jamais derivada parcial. Pronuncie o diferencial comum d como dê di seguido da variável, nunca dél: dx = dê di xis, dy = dê di ípsilon, dz = dê di zê, dt = dê di tê, du = dê di u, inclusive em integrais, derivadas ordinárias e produtos de diferenciais. Reserve dél exclusivamente para ∂ (ou o comando LaTeX partial). Preserve a distinção em todas as variáveis. "
    "Para cada fração, vertical ou escrita com / ou ⁄, diga: Fração, numerador, [expressão de cima], "
    "denominador, [expressão de baixo], fim da fração. Nunca diga barra em uma fração. Preserve o sinal externo e os agrupamentos. Exemplo: -3/5 = sinal menos, fração, numerador três, denominador cinco, fim da fração. "
    "Leia parênteses como abre parênteses e fecha parênteses, expoentes como ao quadrado, "
    "ao cubo etc., e índices como subscrito xis, subscrito ípsilon, subscrito zê. "
    "REGRA OBRIGATÓRIA DE MAIÚSCULAS PARA TODAS AS LETRAS: sempre que uma letra "
    "estiver em maiúscula, diga o nome da letra seguido de maiúsculo (ou maiúscula "
    "conforme a pronúncia natural); se estiver em minúscula, diga apenas o nome "
    "da letra, sem falar minúsculo. Preserve a diferença em todas as fórmulas, "
    "vetores, índices e variáveis, incluindo letras gregas quando houver distinção. "
    "Exemplos: F = efe maiúsculo; f = efe; Fₓ = efe maiúsculo subscrito xis; "
    "Rₓ = érre maiúsculo subscrito xis; x = xis; X = xis maiúsculo; "
    "A = á maiúsculo; a = á. Não anuncie maiúsculo para símbolos ∂ ou ∇. "
    "Leia x como xis, y como ípsilon e z como zê. "
    "Para ∇ diga sinal de gradiente. Leia módulos e integrais indicando limites "
    "e delimitadores necessários. Não use Markdown nem LaTeX; entregue somente as palavras "
    "que serão pronunciadas. Se o enunciado ou a resolução estiver ilegível, não invente."
)

def prompt_ditado_exercicio(numero):
    return PROMPT_DITADO_EXERCICIO.replace("{numero}", str(numero))

# =========================================================
# PADRÃO COMPARTILHADO: RESOLVER -> OTIMIZAR -> NARRAR
# Exemplos aprovados no laboratório também orientam a ESP32.
# =========================================================
import json

PASTA_TREINAMENTO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "treinamento_ia")
os.makedirs(PASTA_TREINAMENTO, exist_ok=True)
ARQUIVO_EXEMPLOS = os.path.join(PASTA_TREINAMENTO, "exemplos_aprovados.json")
exemplos_lock = threading.RLock()

PADRAO_RESOLUCAO = 'Resolva somente o exercício solicitado, em português brasileiro, como prova discursiva de detalhamento intermediário, objetiva e pronta para copiar no caderno. Mostre a fórmula geral antes de substituir os dados, as transformações matemáticas necessárias e o resultado. Não faça uma resolução telegráfica nem uma aula extensa. Use preferencialmente títulos curtos e cálculos; explique em palavras somente decisões que não estejam claras nas fórmulas. Não descreva verbalmente uma parametrização, substituição ou soma já escrita matematicamente. Agrupe operações aritméticas simples, cancelamentos evidentes e simplificações consecutivas na mesma linha quando legíveis. Em derivadas, mostre a expressão, a regra aplicada quando necessária e o resultado. Em integrais, preserve substituição, simplificação relevante do integrando, primitiva e avaliação dos limites; agrupe a avaliação e a aritmética simples quando possível. Não salte diretamente de uma integral não trivial ao resultado. Se o integrando for zero, conclua imediatamente. Em equações preserve isolamentos relevantes; em Física mantenha unidades e conversões pertinentes. Para função potencial, preserve integração com função arbitrária, comparação das derivadas com as componentes restantes, determinação das funções arbitrárias e conclusão. Para rotacional e divergente, mostre fórmulas e derivadas individuais. Em curvas, preserve todos os trechos, parametrizações, diferenciais, orientação e limites. Identifique os extremos no título de cada trecho, sem repetir em parágrafos. Para cada trecho, mostre substituição, integrando simplificado, primitiva e contribuição com avaliação dos limites. Some as contribuições uma única vez, agrupando cancelamentos e aritmética. Justifique condições de teoremas quando necessárias. Não repita a fórmula geral em cada trecho. Não invente dados nem resolva outros subitens desnecessariamente. Use texto Unicode, sem Markdown ou LaTeX, com uma transformação matemática relevante por linha, agrupando operações simples. Integrais definidas no formato INT{inferior}{superior}; indefinidas com ∫. Use títulos em linhas próprias começando por Passo, sem numeração (o renderizador numera). Toda linha de explicação em linguagem natural ou subtítulo explicativo deve começar exatamente com Escrever: (sem parênteses). Não coloque esse prefixo nos títulos Passo, no título Resultado final nem nas linhas de cálculo. Prefira explicações curtas que caibam em uma linha. Este padrão prevalece sobre exemplos antigos e material de referência quanto ao nível de detalhe. No bloco Resultado final, escreva somente o valor ou expressão resultante, sem repetir o nome, símbolo ou operação já calculada (integral, gradiente, rotacional, derivada etc.) nem o sinal de igual introdutório. Preserve unidades, constantes de integração, condições, identificação de múltiplas respostas e equações quando indispensáveis ao significado (por exemplo, soluções de equações ou funções implícitas). A regra vale para todas as matérias e exercícios e somente para o bloco final. Termine com Resultado final em linha própria e a expressão conclusiva; evite repetir a expressão conclusiva imediatamente antes desse título.  REGRA PRIORITÁRIA DE JUSTIFICATIVA: quando o enunciado pedir justifique, explique ou por quê, responda diretamente à pergunta com uma explicação textual fundamentada, iniciada por Escrever:. Se um resultado de subitem anterior for conhecido ou puder ser estabelecido com segurança, cite-o sem repetir sua resolução completa. Nunca invente resultados anteriores; se necessário, apresente apenas o cálculo indispensável para fundamentar a resposta. Não substitua a justificativa por uma sequência de contas sem conclusão. As exigências de detalhamento de cálculos e completude geométrica aplicam-se somente aos cálculos realmente necessários ao item solicitado. Para perguntas conceituais, o bloco Resultado final pode conter uma conclusão textual curta, em vez de uma expressão numérica; mantenha o prefixo Escrever: nas linhas explicativas. Esta regra também vale na revisão e prevalece sobre instruções de detalhamento incompatíveis. Retorne somente a resolução.'

EXEMPLO_APROVADO = 'EXEMPLO DE ESTILO INTERMEDIÁRIO (não copie valores):\nPasso Integração em x\n∂φ/∂x = 2xy+z²\nφ = ∫(2xy+z²) dx = x²y+xz²+g(y,z)\nPasso Integração em y\n∂φ/∂y = x²+∂g/∂y = x²+2yz\n∂g/∂y = 2yz\ng(y,z) = ∫2yz dy = y²z+h(z)\nPasso Verificação em z\nφ = x²y+xz²+y²z+h(z)\n∂φ/∂z = 2xz+y²+h′(z) = 2xz+y²\nh′(z) = 0 ⇒ h(z) = C\nEscrever: Como ∇φ = F, o campo é conservativo.\nResultado final\nx²y+xz²+y²z+C'

def carregar_exemplos_aprovados():
    with exemplos_lock:
        try:
            with open(ARQUIVO_EXEMPLOS, 'r', encoding='utf-8') as f:
                dados = json.load(f)
            return dados if isinstance(dados, list) else []
        except (OSError, ValueError):
            return []

def contexto_exemplos():
    exemplos = carregar_exemplos_aprovados()[-5:]
    if not exemplos:
        return EXEMPLO_APROVADO
    blocos = [EXEMPLO_APROVADO, "EXEMPLOS APROVADOS PELO USUÁRIO (referência de estilo, nunca copie resultados):"]
    for ex in exemplos:
        blocos.append("Resolução aprovada:\n" + ex['esperada'][:4000] +
                      "\nErro a evitar: " + ex.get('erro', '')[:1200])
    return "\n\n".join(blocos)

REGRA_COMPLETUDE_CURVAS = '\nREGRA DE COMPLETUDE GEOMÉTRICA (OBRIGATÓRIA): identifique todos os trechos da fronteira fechada, inclusive segmentos implícitos. Determine extremos e orientação; apresente-os uma única vez, preferencialmente nos títulos dos trechos. Confira internamente a continuidade e o fechamento, sem narrar essa conferência, salvo se solicitada. Preserve parametrizações, diferenciais, limites e todas as contribuições. Exemplo: para 0 ≤ x ≤ 1 e 0 ≤ y ≤ x², a fronteira anti-horária possui y=0 de (0,0) a (1,0), x=1 de (1,0) a (1,1), y=x² de (1,1) a (0,0). Não copie valores nem presuma três trechos em outros exercícios. Corrija trechos ausentes antes de entregar. Faça os cálculos auxiliares necessários sem resolver separadamente outros subitens.\n'

def garantir_titulo_resultado_final(resolucao):
    """Garante um único marcador audível antes da última expressão conclusiva."""
    import re
    linhas = [linha.rstrip() for linha in str(resolucao).splitlines()]
    # Não transforma mensagens de erro ou ausência de enunciado em respostas matemáticas.
    texto = " ".join(linhas).lower()
    if not linhas or any(x in texto for x in (
        "enunciado não encontrado", "enunciado nao encontrado",
        "não encontrei o enunciado", "nao encontrei o enunciado",
        "revisao_insegura", "revisão insegura"
    )):
        return resolucao
    # Preserva blocos finais existentes, inclusive resultados sem sinal de igual.
    marcadores = [i for i, linha in enumerate(linhas) if re.fullmatch(r"\s*(?:#{1,4}\s*)?resultado\s+final\s*[:：.]?\s*", linha, re.I)]
    if len(marcadores) == 1 and any(l.strip() for l in linhas[marcadores[0]+1:]):
        return "\n".join(linhas).strip()
    # Remove somente títulos isolados; mantém expressões e cálculos intactos.
    linhas = [linha for linha in linhas if not re.fullmatch(
        r"\s*(?:#{1,4}\s*)?resultado\s+final\s*[:：.]?\s*", linha, re.I
    )]
    while linhas and not linhas[-1].strip():
        linhas.pop()
    if not linhas:
        return resolucao
    # Não cria um resultado numérico: usa a última linha já produzida e auditada.
    ultima = linhas.pop().strip()
    if not ultima or not any(c in ultima for c in "=≃≈→:"):
        linhas.append(ultima)
        return "\n".join(linhas).strip()  # Evita inventar conclusão.
    while linhas and not linhas[-1].strip():
        linhas.pop()
    return "\n".join(linhas + ["", "Resultado final", ultima]).strip()


def resolver_texto_aprovado(numero, imagem_url, arquivo_base_id=None):
    """Fluxo único para laboratório e exercícios escritos enviados pela ESP32."""
    conteudo = [{'type': 'input_text', 'text': (
        f'Leia a imagem e resolva SOMENTE o exercício {numero}.\n' +
        PADRAO_RESOLUCAO + '\n\n' + REGRA_COMPLETUDE_CURVAS + '\n\n' + contexto_exemplos())}]
    if arquivo_base_id:
        conteudo.append({'type':'input_file','file_id':arquivo_base_id})
    conteudo.append({'type':'input_image','image_url':imagem_url})
    primeira = openai_client.responses.create(model=OPENAI_MODEL,
        input=[{'role':'user','content':conteudo}])
    escrita = (primeira.output_text or '').strip()
    if not escrita:
        raise ValueError('A IA não produziu a resolução escrita.')

    # Revisão com acesso à foto original: verifica também cortes indevidos de cálculos.
    segunda = openai_client.responses.create(model=OPENAI_MODEL,
        input=[{'role':'user','content':[
            {'type':'input_text','text':(
                'Revise esta resolução comparando-a à FOTO ORIGINAL. ' + REGRA_COMPLETUDE_CURVAS + ' Corrija erros matemáticos, '
                'sinais, limites e resultados. Complete somente etapas essenciais ausentes. Preserve fórmulas, substituições, parametrizações, diferenciais, primitivas e avaliação dos limites. Agrupe aritmética simples e cancelamentos; retire explicações que repetem fórmulas e resultados duplicados. Não expanda uma resolução correta apenas para detalhar operações evidentes. A revisão deve respeitar o padrão intermediário objetivo. '
                'Não use LaTeX ou comandos como frac, partial, nabla; somente texto Unicode legível. '
                'Preserve o método mais simples e a notação legível. '
                'Se não puder conferir a matemática, responda somente REVISAO_INSEGURA. '
                'Em qualquer tipo de exercício, mantenha Resultado final exatamente uma vez, imediatamente antes da última expressão conclusiva. '
                'Devolva SOMENTE a resolução escrita corrigida.\n\n' +
                PADRAO_RESOLUCAO + '\n\nRESOLUÇÃO ORIGINAL:\n' + escrita)},
            {'type':'input_image','image_url':imagem_url}
        ]}])
    escrita = (segunda.output_text or '').strip()
    if not escrita or escrita == 'REVISAO_INSEGURA':
        raise ValueError('REVISAO_INSEGURA')

    escrita = garantir_titulo_resultado_final(escrita)

    return escrita


def marcar_pontuacao_narracao(linha):
    import re
    # O prefixo Escrever: e um comando de ditado, nao parte do conteudo.
    prefixo = re.match(r'^Escrever\s*:', linha, flags=re.I)
    inicio = linha[:prefixo.end()] if prefixo else ''
    corpo = linha[len(inicio):]
    mapa = {',': ' VIRGULA_ORIGINAL ', ';': ' PONTO_VIRGULA_ORIGINAL ', ':': ' DOIS_PONTOS_ORIGINAL '}
    return inicio + re.sub(r'[,;:]', lambda m: mapa[m.group()], corpo)


def restaurar_pontuacao_narracao(texto):
    import re
    mapa = {'VIRGULA_ORIGINAL': 'vírgula', 'PONTO_VIRGULA_ORIGINAL': 'ponto e vírgula', 'DOIS_PONTOS_ORIGINAL': 'dois pontos'}
    return re.sub(r'PONTO_VIRGULA_ORIGINAL|DOIS_PONTOS_ORIGINAL|VIRGULA_ORIGINAL',
                  lambda m: mapa[m.group().upper()], texto, flags=re.I)


def numerar_passos_para_narracao(linhas):
    import re
    saida = []
    numero = 0
    for linha in linhas:
        final = bool(re.match(r'^(?:Passo\s+\d+\s*[-–—:]?\s*)?Resultado final\s*:?$', linha, re.I))
        etapa = final or bool(re.match(r'^(?:Passo\b|\d+[.)]\s|Rotacional\s*:?$|Divergente\s*:?$|Função potencial\s*:?$)', linha, re.I))
        if etapa:
            numero += 1
            descricao = re.sub(r'^(?:Passo\s*(?:\d+)?\s*[-–—:]?\s*|\d+[.)]\s*)', '', linha, flags=re.I)
            saida.append(f'ANUNCIO_ETAPA_{numero}_FIM ' + ('Resultado final' if final else descricao))
        else:
            saida.append(linha)
    if saida and not numero:
        saida.insert(0, 'ANUNCIO_ETAPA_1_FIM Desenvolvimento')
        numero = 1
    return saida, numero


def restaurar_anuncios_passos(texto, total):
    import re
    padrao = r'ANUNCIO_ETAPA_(\d+)_FIM'
    encontrados = [int(n) for n in re.findall(padrao, texto, flags=re.I)]
    if encontrados != list(range(1, total + 1)):
        raise ValueError('Narração não preservou todos os anúncios dos passos; tente gerar novamente.')
    nomes = ['zero', 'um', 'dois', 'três', 'quatro', 'cinco', 'seis', 'sete', 'oito', 'nove', 'dez']
    return re.sub(padrao, lambda m: 'Passo ' + (nomes[int(m[1])] if int(m[1]) < len(nomes) else m[1]), texto, flags=re.I)


def narrar_texto_aprovado(escrita):
    # A narração acompanha a resolução escrita, linha por linha, sem alterar a matemática.
    # As quebras são enumeradas para reduzir a chance de a IA pular a locução de transição.
    linhas_escritas = [linha.strip() for linha in escrita.splitlines() if linha.strip()]
    linhas_escritas, total_passos = numerar_passos_para_narracao(linhas_escritas)
    escrita_para_narrar = "\n".join(
        f"LINHA {indice}: {marcar_pontuacao_narracao(pronunciar_setas(_formatar_integral_interna(linha, modo='voz')))}" for indice, linha in enumerate(linhas_escritas, 1)
    )
    terceira = openai_client.responses.create(model=OPENAI_MODEL,
        input=[{'role':'user','content':[{'type':'input_text','text':(
            'Transforme a RESOLUÇÃO ESCRITA em narração LITERAL, sem resolver novamente. '
            'Cada LINHA numerada corresponde a uma linha visual da imagem. Não fale os números '
            'de identificação LINHA 1, LINHA 2 etc. Antes de CADA linha depois da primeira, '
            'diga exatamente Linha de baixo. Inclusive antes de um novo título ou resultado. '
            'Preserve literalmente cada token ANUNCIO_ETAPA_N_FIM recebido (N é o número original), exatamente uma vez e na ordem original. Não escreva Passo nem o número por extenso junto ao token: o código fará isso. Insira [PAUSA_PASSO_NUMERO] imediatamente depois do token e [PAUSA_PASSO_TITULO] depois do título. Fale os títulos Rotacional e Divergente quando aparecerem. Após anunciar o número de cada Passo, insira [PAUSA_PASSO_NUMERO], depois leia o título completo e insira [PAUSA_PASSO_TITULO] antes de continuar com os cálculos. Exemplo: Passo um [PAUSA_PASSO_NUMERO] Calcular o rotacional [PAUSA_PASSO_TITULO]. Se não houver título, insira somente [PAUSA_PASSO_NUMERO]. Não use esses marcadores em outras linhas nem os pronuncie. '
            'Nas linhas iniciadas por Escrever:, pronuncie Escrever, faça uma pequena pausa e leia integralmente a explicação. Não pronuncie dois pontos nem acrescente parênteses ao marcador. Nessas linhas, Escrever substitui Linha de baixo, inclusive quando não forem a primeira linha. Imediatamente após Escrever insira [DITADO_INICIO], depois leia integralmente a linha explicativa e termine com [DITADO_FIM]. Use exatamente um par por linha Escrever:, nunca em linhas de cálculo ou títulos. Não pronuncie os marcadores. Nas demais linhas mantenha as regras anteriores. '
            'Em toda expressão matemática, pronuncie literalmente a palavra vírgula para cada vírgula escrita, inclusive em coordenadas, vetores, listas, argumentos de funções, intervalos, números decimais e separação de equações. Nunca substitua uma vírgula matemática por mera pausa. Exemplos: (x,y) vira abre parênteses xis vírgula ípsilon fecha parênteses; 2,5 vira dois vírgula cinco; x=t, y=t² vira xis sinal de igual tê vírgula ípsilon sinal de igual tê ao quadrado. Pronuncie também cada vírgula escrita nas explicações em linguagem natural, inclusive quando separar ideias na mesma linha. Preserve literalmente cada marcador VIRGULA_ORIGINAL recebido; nunca omita esse marcador nem o substitua por pausa. Não fale vírgulas acrescentadas apenas para cadência da narração. '
            'Preserve obrigatoriamente cada marcador VIRGULA_ORIGINAL, PONTO_VIRGULA_ORIGINAL e DOIS_PONTOS_ORIGINAL literalmente, na posição original, sem traduzir, omitir ou duplicar. O código fará a pronúncia desses marcadores. Não confunda os dois pontos do identificador LINHA ou do comando Escrever com a pontuação do conteúdo. Não acrescente marcadores para pontuação de cadência. Exemplo: Para x=0 DOIS_PONTOS_ORIGINAL y=0 PONTO_VIRGULA_ORIGINAL x=2 deve conservar ambos os marcadores. ' 
            'Leia literalmente as descrições de setas já presentes: seta pra direita, seta dupla pra direita, seta pra esquerda, seta dupla pra esquerda, seta pros dois lados e seta dupla pros dois lados. Nunca substitua essas descrições por implica, implica em, equivale ou tende a. Preserve palavras comuns da explicação quando não representarem setas. '
            'Leia todos os sinais: + como sinal mais, − ou - como sinal menos, '
            '= como sinal de igual, × como sinal de multiplicação vetorial quando aplicável, '
            '· como sinal de multiplicação escalar quando aplicável e ÷ como sinal de divisão. '
            'Pronuncie ∂ como dél, NUNCA derivada parcial. Pronuncie o diferencial comum d como dê di seguido da variável, nunca dél: dx = dê di xis, dy = dê di ípsilon, dz = dê di zê, dt = dê di tê, du = dê di u, inclusive em integrais, derivadas ordinárias e produtos de diferenciais. Reserve dél exclusivamente para ∂ (ou o comando LaTeX partial). Preserve a distinção em todas as variáveis. '
            'Para cada fração diga Fração, numerador, conteúdo de cima, denominador, '
            'conteúdo de baixo, fim da fração, preservando cada sinal em ambos. '
            'Esta regra vale igualmente para frações verticais, LaTeX e frações escritas com / ou ⁄. '
            'As fórmulas podem estar em LaTeX validado: interprete cada comando frac com seus dois grupos completos, inclusive aninhados, partial como dél, e os expoentes e subscritos com seus agrupamentos. Nunca leia os nomes dos comandos ou as chaves de LaTeX. '
            'Nunca pronuncie barra nem dividido por quando a barra representar uma fração. '
            'Exemplos: 3/2 = fração, numerador três, denominador dois, fim da fração; '
            '−1/10 = sinal menos, fração, numerador um, denominador dez, fim da fração. '
            'Respeite a precedência e os agrupamentos do numerador e denominador, inclusive frações aninhadas. '
            'Não altere barras que não representem frações matemáticas. '
            'Leia ( como abre parênteses, ) como fecha parênteses, ² como ao quadrado, '
            '³ como ao cubo, x como xis, y como ípsilon, z como zê. '
            'Regra obrigatória para TODAS as letras: pronuncie explicitamente maiúsculo '
            'quando a letra escrita for maiúscula; quando for minúscula, fale só o nome '
            'da letra, sem dizer minúsculo. Preserve maiúsculas em vetores, componentes, '
            'índices e variáveis. F = efe maiúsculo; f = efe; Fₓ = efe maiúsculo '
            'subscrito xis; Rₓ = érre maiúsculo subscrito xis; Rᵧ = érre maiúsculo '
            'subscrito ípsilon; R_z = érre maiúsculo subscrito zê; X = xis maiúsculo; '
            'x = xis. Para ∇ diga sinal de gradiente. '
            'Leia integrais definidas como integral de limite inferior até limite superior, preservando ambos; nunca fale INT ou chaves da marcação interna. '
            'No bloco Resultado final, leia somente o resultado escrito, sem acrescentar o nome da operação, a fórmula inicial ou sinal de igual que não esteja escrito. Preserve todas as informações indispensáveis presentes. '
            'Não acrescente explicações, justificativas, contas nem palavras introdutórias. '
            'Leia todos os termos e sinais de cada linha, inclusive zeros e cancelamentos. Nunca resuma. '
            'Não diga Pula linha nem Próxima linha. Sem Markdown ou LaTeX. '
            'Responda SOMENTE o texto que será falado. '
            'EXEMPLO DE LEITURA: Rₓ = 6y − 4y = 2y vira '
            'érre maiúsculo subscrito xis, sinal de igual, seis ípsilon, sinal menos, '
            'quatro ípsilon, sinal de igual, dois ípsilon. '
            'EXEMPLO DE FRAÇÃO: ∂(5xz+3y²)/∂y vira '
            'fração, numerador, dél, abre parênteses, cinco xis zê, sinal mais, '
            'três ípsilon ao quadrado, fecha parênteses, denominador, dél ípsilon, fim da fração. '
            'RESOLUÇÃO ESCRITA APROVADA (LINHAS VISUAIS):\n' + escrita_para_narrar
        )}]}])
    narracao = (terceira.output_text or '').strip()
    if not narracao:
        raise ValueError('A IA não produziu o texto para áudio.')
    import re
    esperados = sum(bool(re.match(r'^Escrever\s*:', linha, re.I)) for linha in linhas_escritas)
    marcadores = re.findall(r'\[DITADO_(?:INICIO|FIM)\]', narracao, flags=re.I)
    if [m.upper() for m in marcadores] != ['[DITADO_INICIO]', '[DITADO_FIM]'] * esperados:
        raise ValueError('Narração não preservou os marcadores de ditado; tente gerar novamente.')
    narracao = restaurar_anuncios_passos(narracao, total_passos)
    narracao = restaurar_pontuacao_narracao(narracao)
    return inserir_pausas_passos(pronunciar_setas(narracao))


def executar_resolucao_padronizada(numero, imagem_url, arquivo_base_id=None):
    escrita = resolver_texto_aprovado(numero, imagem_url, arquivo_base_id)
    return escrita, narrar_texto_aprovado(escrita)

# =========================================================
# IA - ANALISA SOMENTE A FOTO NOVA RECEBIDA DA ESP32
# =========================================================

def analisar_foto_nova_com_ia(caminho, nome, manual=False):
    global exercicios_atuais, foto_sessao_atual, nome_foto_sessao_atual, quantidade_exercicios_sessao, gabarito_rapido_disponivel, texto_ultimo_gabarito, audios_exercicios_sessao, indice_audio_atual, id_audio_atual

    if openai_client is None:
        print(">>> IA NAO CONFIGURADA: OPENAI_API_KEY AUSENTE <<<", flush=True)
        adicionar_log_esp32("AVISO", "Foto recebida, mas OPENAI_API_KEY não está configurada.")
        return

    try:
        atualizar_status_ia("LENDO_FOTO", "🟣 IA LENDO A FOTO...", "A foto chegou. Estou identificando os exercícios visíveis.")
        adicionar_log_esp32("INFO", f"IA iniciando análise da foto nova: {nome}")
        print(f">>> IA: ANALISANDO SOMENTE A FOTO NOVA: {nome} <<<", flush=True)

        with open(caminho, "rb") as arquivo:
            imagem_b64 = base64.b64encode(arquivo.read()).decode("ascii")

        resposta = openai_client.responses.create(
            model=OPENAI_MODEL,
            input=[{
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            "Leia a imagem e identifique cada QUESTÃO E CADA SUBITEM legível como opção INDEPENDENTE do menu. "
                            "Se houver questão 1 com itens a e b, devolva EXERCICIO 1A e EXERCICIO 1B em linhas distintas. "
                            "Se houver questão 3 com itens a e b, devolva EXERCICIO 3A e EXERCICIO 3B. "
                            "Cada subitem deve trazer o enunciado comum da questão e a condição específica do subitem. "
                            "Não devolva EXERCICIO 3 contendo a e b juntos quando ambos forem legíveis. "
                            "Preserve obrigatoriamente o NÚMERO REAL impresso ao lado de cada exercício na foto. "
                            "NÃO renumere os exercícios começando em 1. "
                            "Exemplo: se a foto mostrar somente os exercícios 3 e 4, retorne EXERCICIO 3 e EXERCICIO 4. "
                            "Responda EXATAMENTE neste formato, sem introdução e sem markdown:\\n"
                            "EXERCICIO <numero real>: <enunciado completo>\\n"
                            "EXERCICIO <numero real>: <enunciado completo>\\n"
                            "Não invente exercício ilegível."
                        )
                    },
                    {
                        "type": "input_image",
                        "image_url": "data:image/jpeg;base64," + imagem_b64
                    }
                ]
            }]
        )

        texto = (resposta.output_text or "").strip()
        print(">>> IA: EXERCICIOS EXTRAIDOS <<<", flush=True)
        print(texto, flush=True)

        import re
        encontrados = re.findall(
            r"EXERCICIO\s+([A-Za-z0-9._-]+)\s*:\s*(.*?)(?=\nEXERCICIO\s+[A-Za-z0-9._-]+\s*:|\Z)",
            texto,
            flags=re.IGNORECASE | re.DOTALL
        )
        exercicios = [
            {"numero": numero.strip(), "enunciado": enunciado.strip()}
            for numero, enunciado in encontrados
            if enunciado.strip()
        ]

        if not exercicios:
            with lock:
                exercicios_atuais.clear()
                texto_ultimo_gabarito = None
                foto_sessao_atual = None
                nome_foto_sessao_atual = None
                quantidade_exercicios_sessao = 0
                gabarito_rapido_disponivel = False
            adicionar_log_esp32("AVISO", "IA não encontrou exercício legível na foto.")
            if manual and not esp_esta_online():
                atualizar_status_ia("AGUARDANDO", "⚪ IA AGUARDANDO", "Nenhum exercício legível na foto manual.")
                return
            criar_e_enviar_audio_ia(
                "Não consegui detectar nenhum exercício legível nesta imagem. "
                "Aguarde trinta segundos sem apertar o botão. Depois, tire outra foto.",
                menu=False,
                velocidade=1.0
            )
            return

        quantidade = len(exercicios)

        # Verifica se TODAS as questões têm alternativas objetivas.
        # Na dúvida, não oferece o gabarito rápido.
        gabarito_disponivel = False
        try:
            verificacao = openai_client.responses.create(
                model=OPENAI_MODEL,
                input=[{"role": "user", "content": [
                    {"type": "input_text", "text": (
                        "Confira na FOTO ORIGINAL se TODOS os exercícios identificados são questões "
                        "de múltipla escolha com alternativas para marcar (A/B/C/D/E ou similares). "
                        "Responda EXATAMENTE SIM se todos forem de múltipla escolha; "
                        "caso haja alguma questão discursiva, cálculo sem alternativas ou dúvida, responda NAO."
                    )},
                    {"type": "input_image", "image_url": "data:image/jpeg;base64," + imagem_b64}
                ]}]
            )
            gabarito_disponivel = (verificacao.output_text or "").strip().upper() == "SIM"
        except Exception as erro_tipo:
            adicionar_log_esp32("AVISO", f"Não foi possível classificar a foto para gabarito rápido: {erro_tipo}")

        with lock:
            # A transcrição serve apenas para contar/montar o menu.
            # A resolução usará novamente a FOTO ORIGINAL.
            global menu_audio_ativo, aguardando_resposta_menu
            menu_audio_ativo = None
            aguardando_resposta_menu = False
            exercicios_atuais = exercicios
            audios_exercicios_sessao.clear()
            indice_audio_atual = 0
            id_audio_atual = None
            foto_sessao_atual = caminho
            nome_foto_sessao_atual = nome
            quantidade_exercicios_sessao = quantidade
            gabarito_rapido_disponivel = gabarito_disponivel
        adicionar_log_esp32("OK", f"Menu: {quantidade} item(ns) independente(s): " + ", ".join(numeros for numeros in [str(e.get("numero", "")) for e in exercicios]))
        atualizar_status_ia("IDENTIFICADOS", f"🟢 {quantidade} EXERCÍCIO(S) IDENTIFICADO(S)", "A leitura terminou. Agora vou preparar o áudio com as opções.")

        # Confirmação visual na ESP32: a IA realmente terminou de ler a foto.
        # Não dispara apenas porque a foto chegou ao servidor.
        with lock:
            socket_atual = esp_ws

        if socket_atual is not None:
            try:
                socket_atual.send("IA_LEU_FOTO")
                adicionar_log_esp32(
                    "OK",
                    "IA terminou de ler a foto; comando IA_LEU_FOTO enviado à ESP32."
                )
            except Exception as erro:
                adicionar_log_esp32(
                    "AVISO",
                    f"IA leu a foto, mas não foi possível enviar IA_LEU_FOTO à ESP32: {erro}"
                )

        numeros_identificados = [str(item.get("numero", "")).strip() for item in exercicios]
        if quantidade == 1:
            identificacao = f"Identifiquei 1 exercício: exercício {numeros_identificados[0]}. "
        else:
            identificacao = (
                f"Identifiquei {quantidade} exercícios: "
                + ", ".join(f"exercício {numero}" for numero in numeros_identificados[:-1])
                + f" e exercício {numeros_identificados[-1]}. "
            )

        texto_menu = identificacao + texto_menu_exercicios(exercicios, incluir_gabarito=gabarito_disponivel)

        if not manual or esp_esta_online():
            criar_e_enviar_audio_ia(texto_menu, menu=True, velocidade=1.0)
        else:
            atualizar_status_ia("AGUARDANDO", "⚪ IA AGUARDANDO", "Foto manual identificada; acompanhe a galeria de resoluções.")

        # Recurso EXTRA: só inicia depois do fluxo principal preparar o menu.
        # Não altera status_ia, esp_ws, áudios nem variáveis da sessão.
        if GERAR_RESOLUCOES_AUTOMATICAS:
            iniciar_resolucoes_em_segundo_plano(caminho, nome, exercicios, manual=manual)


    except Exception as erro:
        print(">>> ERRO NA ANALISE DA IA:", repr(erro), flush=True)
        adicionar_log_esp32("ERRO", f"Falha da IA ao analisar {nome}: {erro}")
        atualizar_status_ia("ERRO", "🔴 ERRO NA IA", "Falha durante a análise da foto. Consulte os logs.")


# =========================================================
# RESOLUÇÕES AUTOMÁTICAS - GALERIA INDEPENDENTE
# =========================================================

def _partes_matematicas(linha):
    """Separa integrais INT{inferior}{superior} sem confundir y² e 1."""
    partes = []
    pos = 0
    while pos < len(linha):
        inicio = linha.find("INT{", pos)
        if inicio < 0:
            partes.append(("texto", linha[pos:]))
            break
        if inicio > pos:
            partes.append(("texto", linha[pos:inicio]))
        cursor = inicio + 3
        limites = []
        for _ in range(2):
            if cursor >= len(linha) or linha[cursor] != "{":
                break
            profundidade = 1
            começo = cursor + 1
            cursor += 1
            while cursor < len(linha) and profundidade:
                if linha[cursor] == "{":
                    profundidade += 1
                elif linha[cursor] == "}":
                    profundidade -= 1
                cursor += 1
            if profundidade:
                break
            limites.append(linha[começo:cursor-1])
        if len(limites) == 2:
            partes.append(("integral", limites))
            pos = cursor
        else:
            partes.append(("texto", linha[inicio:inicio+4]))
            pos = inicio + 4
    return partes


def _formatar_integral_interna(linha, modo='visual'):
    partes = []
    for tipo, valor in _partes_matematicas(linha):
        if tipo == 'texto':
            partes.append(valor)
        else:
            inferior, superior = valor
            if modo == 'voz':
                partes.append('integral de ' + inferior + ' até ' + superior + ' ' if inferior or superior else 'integral ')
            else:
                limites = [v.translate(str.maketrans({'²': '^2', '³': '^3', '−': '-'})) for v in (inferior, superior)]
                partes.append(r'$\int_{' + limites[0] + '}^{' + limites[1] + '}$')
    return ''.join(partes)


def _svg_resolucao(titulo, conteudo):
    """SVG com limites de integração posicionados em cima e embaixo."""
    largura, margem, passo = 1200, 55, 44
    linhas = []
    for paragrafo in conteudo.splitlines():
        if not paragrafo.strip():
            linhas.append("")
        elif "INT{" in paragrafo:
            # Nunca quebrar uma fórmula dentro dos limites de integração.
            linhas.append(paragrafo.strip())
        else:
            linhas.extend(textwrap.wrap(paragrafo, width=82,
                                        break_long_words=False,
                                        break_on_hyphens=False) or [""])
    linhas = linhas[:360]
    altura = max(360, 180 + len(linhas) * passo + 65)
    elementos = [f'<text x="{margem}" y="85" font-size="36" font-weight="bold" fill="#e8f0ff">{html.escape(titulo)}</text>']
    for i, linha in enumerate(linhas):
        y = 155 + i * passo
        if "INT{" not in linha:
            elementos.append(f'<text x="{margem}" y="{y}" font-size="24" fill="#e2e8f0">{html.escape(linha)}</text>')
            continue
        x = float(margem)
        for tipo, valor in _partes_matematicas(linha):
            if tipo == "texto":
                if not valor:
                    continue
                elementos.append(f'<text x="{x:.1f}" y="{y}" font-size="24" fill="#e2e8f0">{html.escape(valor)}</text>')
                # Estimativa conservadora; funciona sem instalar fontes/pacotes.
                x += sum(7 if c in " il.,:;()" else 14 if c in "MW" else 12.8 for c in valor)
            else:
                inferior, superior = valor
                # O símbolo integral e seus limites ocupam um bloco independente.
                elementos.append(f'<text x="{x:.1f}" y="{y+5}" font-size="48" fill="#e2e8f0">∫</text>')
                lx = x + 29
                elementos.append(f'<text x="{lx:.1f}" y="{y-17}" font-size="17" fill="#e2e8f0">{html.escape(superior)}</text>')
                elementos.append(f'<text x="{lx:.1f}" y="{y+19}" font-size="17" fill="#e2e8f0">{html.escape(inferior)}</text>')
                x += 42 + max(len(inferior), len(superior)) * 10
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{largura}" height="{altura}" '
            f'viewBox="0 0 {largura} {altura}"><rect width="100%" height="100%" fill="#101827"/>'
            + ''.join(elementos) + '</svg>')



# =========================================================
# IMAGENS MATEMÁTICAS PNG (sem MathJax no navegador)
# Requer matplotlib no requirements.txt do Render.
# =========================================================
_trava_render_png = threading.Lock()

def _latex_para_imagem(escrita, titulo, destino, linhas_validadas=None):
    """Formata o texto revisado em linhas LaTeX e renderiza com mathtext.
    Se a conversão falhar, tenta novamente; nunca publica fallback sem formatação.
    """
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from PIL import Image
    import re

    originais = [v.strip() for v in escrita.splitlines() if v.strip()]
    # Conversão dedicada: NÃO pede nova solução, apenas transcrição visual.
    pedido = (
        'Converta a resolução a seguir em linhas para renderização matemática. '
        'NÃO resolva novamente, NÃO mude nenhuma operação, valor, sinal ou ordem. '
        'Responda APENAS uma linha por linha de saída. Cada linha deve ser '
        'MAT: <expressão LaTeX> para fórmulas ou TXT: <texto> para títulos e explicações. '
        'Use \\frac{\\partial(...)}{\\partial y} para derivadas parciais, '
        'frações verticais \\frac{a}{b}, \\nabla, \\times, \\cdot, '
        'expoentes ^{2} e subscritos _{x}. '
        r'OBRIGATÓRIO: represente TODAS as frações matemáticas com \frac{numerador}{denominador}, inclusive numéricas, algébricas, derivadas, primitivas, limites e resultados intermediários e finais. Nunca deixe / ou ⁄ como operador de fração em MAT. Exemplos: 3/2 vira \frac{3}{2}; -1/10 vira -\frac{1}{10}; t^2/2 vira \frac{t^{2}}{2}. Preserve precedência, sinais e agrupamentos; não simplifique nem recalcule. Revise todas as linhas MAT antes de responder. '
        'Não use \\begin, \\end, \\left, \\right, \\text, alinhamentos, '
        'delimitadores $ ou \\[. '
        'Mathtext do matplotlib será usado, portanto produza comandos simples. '
        'Não agrupe operações de linhas distintas. '
        'Toda linha iniciada por Escrever: deve ser TXT, preservada literalmente, inclusive os dois pontos. '
        'Preserve os títulos existentes como TXT, sem criar outros. Não invente cálculos nem omita linhas. Preserve os títulos específicos de cada assunto, acrescentando numeração apenas na apresentação visual. Preserve como TXT os quatro títulos Passo Integração em x, Passo Integração em y, Passo Verificação em z e Resultado final, quando presentes; não transforme títulos em MAT. Preserve TODAS as linhas de integração, incluindo integrais indefinidas ∫(expressão) dx, dy ou dz, usando o comando int no LaTeX. Preserve o título Função potencial como TXT. '
        'Em derivadas de componentes, represente F_x, F_y, F_z diretamente no numerador: '
        r'use \frac{\partial F_x}{\partial x}, NUNCA \frac{\partial(F_x)}{\partial x}; '
        'não adicione parênteses que não existam no texto original. '
        'Para INT{a}{b}, escreva \\int_{a}^{b}. '
        'Cada linha original numerada deve gerar exatamente uma linha com o mesmo número, no formato 1 MAT: ... ou 1 TXT: ... . Não acrescente títulos nem combine linhas. Preserve títulos e texto existentes. RESOLUÇÃO ORIGINAL:\n' + '\n'.join(f'{i} {v}' for i,v in enumerate(originais,1))
    )
    from matplotlib.mathtext import MathTextParser
    parser = MathTextParser('agg')
    motivo = ''
    for tentativa in range(3):
        try:
            resposta = openai_client.responses.create(model=OPENAI_MODEL,
                input=[{'role':'user','content':[{'type':'input_text','text':pedido +
                    '\nClassifique como MAT toda linha de cálculo, inclusive fórmulas com frações. '
                    'Use \\frac também para derivadas. Não use barras de divisão em MAT. '
                    'Para texto misturado com fórmulas, use MAT com palavras em \\mathrm{...} e espaços escapados. '
                    'Corrija os erros da tentativa anterior: ' + motivo}]}])
            convertidas = {}
            for linha in (resposta.output_text or '').splitlines():
                m = re.fullmatch(r"\s*(\d+)\s+(MAT|TXT):\s*(.+)", linha)
                if not m: raise ValueError('Formato de linha inválido')
                i = int(m.group(1))
                if i in convertidas: raise ValueError('Linha duplicada')
                convertidas[i] = ('math' if m.group(2)=='MAT' else 'text', m.group(3).strip().strip('$'))
            if set(convertidas) != set(range(1, len(originais)+1)):
                raise ValueError('Conversão incompleta')
            itens = []
            for i, original in enumerate(originais, 1):
                tipo, valor = convertidas[i]
                titulo_ou_prosa = bool(re.match(r'^(?:Escrever\s*:|Passo\b|Resultado final\b|Rotacional\s*:?$|Divergente\s*:?$|Função potencial\s*:?$)', original, re.I))
                if titulo_ou_prosa:
                    tipo, valor = 'text', original
                if tipo == 'text':
                    valor = original
                    if not titulo_ou_prosa and (re.search(r'[/⁄∂∫=]', original)):
                        raise ValueError(f'Linha {i}: expressão matemática classificada como TXT')
                else:
                    if re.search(r'[/⁄]', valor):
                        raise ValueError(f'Linha {i}: barra residual em fórmula')
                    if re.search(r'[/⁄]', original) and r'\frac' not in valor:
                        raise ValueError(f'Linha {i}: fração ausente')
                    with _trava_render_png:
                        parser.parse('$'+valor+'$', dpi=110)
                itens.append((tipo, valor))
            break
        except Exception as erro:
            motivo = str(erro)[:1000]
            print(f'Conversão matemática {tentativa+1}/3: {motivo}', flush=True)
    else:
        raise ValueError('Não foi possível validar a formatação matemática: ' + motivo)
    def desenhar(itens):
        from matplotlib.lines import Line2D
        import re
        linhas = []
        numero = 0
        for tipo, valor in itens:
            valor = valor.strip()
            if not valor:
                continue
            final = tipo == 'text' and bool(re.match(r'^(?:Passo\s+\d+\s*[-–—:]?\s*)?Resultado final\s*:?$', valor, re.I))
            etapa = tipo == 'text' and (final or bool(re.match(r'^(?:Passo\b|\d+[.)]\s|Rotacional\s*:?$|Divergente\s*:?$|Função potencial\s*:?$)', valor, re.I)))
            if etapa:
                numero += 1
                descricao = re.sub(r'^(?:Passo\s*(?:\d+)?\s*[-–—:]?\s*|\d+[.)]\s*)', '', valor, flags=re.I)
                valor = f'Passo {numero} — ' + ('Resultado final' if final else descricao)
                linhas.append(('final' if final else 'etapa', valor))
            else:
                linhas.append((tipo, valor))
        if linhas and not any(t in ('etapa', 'final') for t, v in linhas):
            linhas.insert(0, ('etapa', 'Passo 1 — Desenvolvimento'))
        altura = 1.15 + sum(.85 if t in ('etapa', 'final') else .65 for t, v in linhas)
        fig = Figure(figsize=(13, max(3.5, altura)), dpi=110, facecolor='white')
        FigureCanvasAgg(fig)
        altura = max(3.5, altura)
        fig.text(.045, 1-.20/altura, titulo, fontsize=22, fontweight='bold', va='top', color='#17233a')
        pos = .95
        em_final = False
        try:
            for tipo, conteudo in linhas:
                if tipo in ('etapa', 'final'):
                    y = 1-pos/altura
                    fig.add_artist(Line2D([.045,.955], [y,y], transform=fig.transFigure, color='#9ca3af', linewidth=1))
                    fig.text(.045, y-.13/altura, conteudo, fontsize=17, fontweight='bold', va='top', color='#17233a')
                    em_final = tipo == 'final'
                    pos += .85
                else:
                    caixa = dict(boxstyle='square,pad=0.25', facecolor='white', edgecolor='#17233a') if em_final else None
                    texto = ('$' + conteudo + '$' if tipo == 'math' and 'INT{' not in conteudo else _formatar_integral_interna(conteudo))
                    fig.text(.055, 1-pos/altura, texto, fontsize=16 if tipo == 'math' else 14, va='top', color='#111827', fontfamily='DejaVu Sans', bbox=caixa)
                    pos += .65
            fig.savefig(temporario, format='png', dpi=110, facecolor='white', transparent=False)
        finally:
            fig.clear()
    temporario = destino + "." + uuid.uuid4().hex + ".tmp"
    def validar():
        with Image.open(temporario) as im:
            im.load()
            if im.mode == "RGBA" and im.getchannel("A").getextrema() != (255, 255):
                raise ValueError("PNG com transparência inesperada")
            if im.width < 100 or im.height < 100:
                raise ValueError("PNG com dimensões inválidas")
        os.replace(temporario, destino)
    try:
        with _trava_render_png:
            desenhar(itens)
            validar()
        if linhas_validadas is not None:
            linhas_validadas.extend(valor for tipo, valor in itens)
    finally:
        if os.path.exists(temporario):
            os.remove(temporario)
    return destino


def _criar_png_resolucao(escrita, titulo, prefixo='treinador', linhas_validadas=None):
    nome = f'{prefixo}_{uuid.uuid4().hex[:12]}.png'
    destino = os.path.join(PASTA_RESOLUCOES, nome)
    _latex_para_imagem(escrita, titulo, destino, linhas_validadas)
    return '/resolucoes/' + nome


# Fonte compartilhada entre galeria e áudio, por foto e subitem.
_resolucoes_compartilhadas = {}
_travas_resolucoes = {}

def obter_resolucao_compartilhada(nome, numero, imagem_url, arquivo_base_id, indice):
    chave = (nome, str(numero).strip().upper())
    with resolucoes_lock:
        trava = _travas_resolucoes.setdefault(chave, threading.Lock())
    with trava:
        registro = _resolucoes_compartilhadas.get(chave)
        if registro is None:
            escrita = resolver_texto_aprovado(numero, imagem_url, arquivo_base_id)
            registro = {'escrita': escrita, 'imagem': None}
            _resolucoes_compartilhadas[chave] = registro
        if registro['imagem'] is None:
            linhas_validadas = []
            registro['imagem'] = _criar_png_resolucao(registro['escrita'], f'Exercício {numero}',
                prefixo=f'{os.path.splitext(nome)[0]}__{indice:02d}', linhas_validadas=linhas_validadas)
            registro['escrita'] = '\n'.join(linhas_validadas)
        return registro['escrita']


def criar_audio_simulacao(escrita, numero, nome, imagem_nome=None):
    velocidade = velocidade_efetiva(0.55)
    # Geração exclusiva da galeria; não envia comandos à ESP32.
    import tempfile
    import wave
    texto = preparar_texto_para_tts(narrar_texto_aprovado(escrita))
    if not texto.strip():
        raise ValueError("Narração vazia")
    partes = dividir_narracao_com_ditado(texto)
    audio_id = uuid.uuid4().hex[:12]
    caminho_wav = os.path.join(AUDIO_DIR, audio_id + ".wav")
    filtro = filtro_volume_audio()
    try:
        with tempfile.TemporaryDirectory(dir=AUDIO_DIR) as pasta:
            with wave.open(caminho_wav, "wb") as final:
                final.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                for indice, (parte, fator) in enumerate(partes, 1):
                    with _trava_audio_individual:
                        _estados_audio_individual[imagem_nome] = {"estado": "gerando", "progresso": f"{indice}/{len(partes)}"}
                    if isinstance(parte, int):
                        final.writeframes(b"\x00" * (16000 * parte))  # silencio PCM em segundos
                        continue
                    mp3 = os.path.join(pasta, "parte.mp3")
                    wav = os.path.join(pasta, "parte.wav")
                    try:
                        fala = openai_client.audio.speech.create(model=OPENAI_TTS_MODEL,
                            voice=OPENAI_TTS_VOICE, input=parte, response_format="mp3", speed=velocidade)
                        fala.stream_to_file(mp3)
                    except Exception as erro:
                        raise RuntimeError(f"API de áudio, parte {indice}/{len(partes)}: {type(erro).__name__} (HTTP {getattr(erro, 'status_code', None) or 'indisponível'})") from erro
                    resultado = subprocess.run([FFMPEG, "-y", "-i", mp3, "-vn", "-af", filtro + (",atempo=0.7" if fator == 0.7 else ""),
                        "-acodec", "pcm_s16le", "-ar", "8000", "-ac", "1", wav],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
                    if resultado.returncode:
                        raise RuntimeError(f"FFmpeg falhou na parte {indice}: " + resultado.stderr.decode(errors="replace")[-350:])
                    with wave.open(wav, "rb") as trecho:
                        final.writeframes(trecho.readframes(trecho.getnframes()))
        with lock:
            audios[audio_id] = {"arquivo": caminho_wav, "recebido": False,
                "criado": time.time(), "menu": False, "tipo_galeria": "resolucao",
                "titulo_galeria": f"Exercício {numero} - {nome}",
                "imagem_resolucao": imagem_nome,
                "tentativas_recuperacao": 0}
    except Exception:
        if os.path.exists(caminho_wav):
            os.remove(caminho_wav)
        raise
    return audio_id


def iniciar_resolucoes_em_segundo_plano(caminho, nome, exercicios, manual=False):
    if openai_client is None or not exercicios:
        return
    job_id = uuid.uuid4().hex[:12]
    with resolucoes_lock:
        resolucoes_jobs[job_id] = {"foto": nome, "estado": "aguardando", "total": len(exercicios), "concluidos": 0}
    threading.Thread(target=_gerar_resolucoes_extras,
                     args=(job_id, caminho, nome, [dict(e) for e in exercicios], manual), daemon=True).start()


def _gerar_resolucoes_extras(job_id, caminho, nome, exercicios, manual=False):
    # Não mexer nas variáveis globais da sessão principal.
    with resolucoes_semaforo:
        with resolucoes_lock:
            resolucoes_jobs[job_id]["estado"] = "processando"
        try:
            with open(caminho, "rb") as f:
                foto_b64 = base64.b64encode(f.read()).decode("ascii")
            for i, exercicio in enumerate(exercicios, 1):
                numero = str(exercicio.get("numero", i))
                enunciado = str(exercicio.get("enunciado", ""))
                try:
                    escrita = obter_resolucao_compartilhada(nome, numero, "data:image/jpeg;base64," + foto_b64,
                                                  material_base_file_id, i)
                except Exception as erro:
                    print(f'GALERIA RESOLUCOES: erro no exercício {numero}: {erro!r}', flush=True)
                finally:
                    with resolucoes_lock:
                        resolucoes_jobs[job_id]["concluidos"] += 1
        except Exception as erro:
            print('GALERIA RESOLUCOES: falha no lote:', repr(erro), flush=True)
        finally:
            with resolucoes_lock:
                resolucoes_jobs[job_id]["estado"] = "concluido"
                # Limita histórico em RAM
                while len(resolucoes_jobs) > 50:
                    resolucoes_jobs.pop(next(iter(resolucoes_jobs)))


_trava_audio_individual = threading.Lock()
_estados_audio_individual = {}
_fila_audio_individual = threading.Semaphore(1)

def _audio_existente(imagem_nome):
    with lock:
        return next((aid for aid, info in audios.items()
                     if info.get("imagem_resolucao") == imagem_nome and os.path.isfile(info.get("arquivo") or "")), None)

def _processar_audio_individual(imagem_nome, escrita, numero, foto):
    with _fila_audio_individual:
        with _trava_audio_individual:
            _estados_audio_individual[imagem_nome] = {"estado": "gerando"}
        try:
            aid = _audio_existente(imagem_nome) or criar_audio_simulacao(escrita, numero, foto, imagem_nome)
            with _trava_audio_individual:
                _estados_audio_individual[imagem_nome] = {"estado": "pronto"}
        except Exception as erro:
            app.logger.exception("Áudio individual: falha na geração")
            with _trava_audio_individual:
                _estados_audio_individual[imagem_nome] = {"estado": "erro", "erro": str(erro)[:500] if isinstance(erro, RuntimeError) else f"Falha: {type(erro).__name__}. Consulte os logs do Render."}

def _solicitar_audio_individual(imagem_nome):
    with _trava_audio_individual:
        aid = _audio_existente(imagem_nome)
        if aid:
            return {"estado": "pronto", "url": f"/api/audios/{aid}/arquivo"}
        estado = _estados_audio_individual.get(imagem_nome, {}).get("estado")
        if estado in ("aguardando", "gerando"):
            return {"estado": estado}
        with resolucoes_lock:
            registros = list(_resolucoes_compartilhadas.items())
        for (foto, numero), registro in registros:
            if os.path.basename(registro.get("imagem") or "") == imagem_nome:
                _estados_audio_individual[imagem_nome] = {"estado": "aguardando"}
                threading.Thread(target=_processar_audio_individual, args=(imagem_nome, registro["escrita"], numero, foto), daemon=True).start()
                return {"estado": "aguardando"}
        raise LookupError("Resolução original indisponível. Gere novamente a resolução.")

@app.route("/api/resolucoes/audio/<nome>", methods=["POST"])
def audio_individual_resolucao(nome):
    if os.path.basename(nome) != nome or not nome.lower().endswith((".png", ".svg")):
        return jsonify({"erro": "Nome inválido"}), 400
    try:
        return jsonify(_solicitar_audio_individual(nome))
    except LookupError as erro:
        return jsonify({"erro": str(erro)}), 404

@app.route("/api/resolucoes", methods=["GET"])
def api_resolucoes():
    foto = request.args.get("foto", "").strip()
    if foto and (os.path.basename(foto) != foto or
                 not foto.lower().endswith((".jpg", ".jpeg"))):
        return jsonify({"erro": "Nome de foto inválido."}), 400
    arquivos = [n for n in os.listdir(PASTA_RESOLUCOES) if n.lower().endswith((".png", ".svg"))]
    if foto:
        prefixo = os.path.splitext(foto)[0] + "__"
        arquivos = [n for n in arquivos if n.startswith(prefixo)]
    arquivos.sort(key=lambda n: os.path.getmtime(os.path.join(PASTA_RESOLUCOES, n)), reverse=True)
    with resolucoes_lock:
        jobs = [dict(j) for j in resolucoes_jobs.values() if not foto or j.get("foto") == foto][-10:]
        disponiveis = {os.path.basename(r.get("imagem") or "") for r in _resolucoes_compartilhadas.values()}
    with lock:
        mapa_audio = {info.get("imagem_resolucao"): f"/api/audios/{aid}/arquivo"
                      for aid, info in audios.items() if os.path.isfile(info.get("arquivo") or "")}
    with _trava_audio_individual:
        estados = dict(_estados_audio_individual)
    return jsonify({"foto": foto or None,
                    "imagens": [{"nome": n, "url": "/resolucoes/" + n,
                                 "audio_url": mapa_audio.get(n),
                                 "audio_estado": "pronto" if n in mapa_audio else (estados.get(n, {}).get("estado") if estados.get(n, {}).get("estado") in ("aguardando", "gerando", "erro") else "disponivel" if n in disponiveis else "indisponivel"),
                                 "audio_erro": estados.get(n, {}).get("erro"),
                                 "audio_progresso": estados.get(n, {}).get("progresso"),
                                 "audio_disponivel": n in disponiveis or n in mapa_audio} for n in arquivos],
                    "jobs": jobs})


@app.route("/resolucoes/baixar/<path:nome>", methods=["GET"])
def baixar_resolucao(nome):
    # Restringe o download aos arquivos de imagem gerados pela galeria.
    if (not nome or os.path.basename(nome) != nome or
            not nome.lower().endswith((".png", ".svg"))):
        return jsonify({"erro": "Nome de imagem inválido."}), 400
    return send_from_directory(PASTA_RESOLUCOES, nome, as_attachment=True,
                               download_name=nome)


@app.route("/resolucoes/<path:nome>", methods=["GET"])
def arquivo_resolucao(nome):
    resposta = send_from_directory(PASTA_RESOLUCOES, nome, as_attachment=False)
    resposta.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return resposta


# =========================================================
# RECEBER FOTO DA ESP32 + GALERIA
# =========================================================

@app.route("/upload-foto", methods=["POST"])
def upload_foto():
    manual = request.headers.get("X-Foto-Manual") == "1"
    if manual and openai_client is None:
        return jsonify({"erro": "OPENAI_API_KEY não configurada."}), 503
    if manual:
        with lock:
            if status_ia.get("estado") != "AGUARDANDO":
                return jsonify({"erro": "Sistema ocupado. Aguarde ou finalize a operação atual."}), 409
    dados = request.get_data(cache=False)

    if not dados:
        return jsonify({"erro": "Foto vazia."}), 400

    # Validação simples de JPEG: FF D8 ... FF D9.
    if len(dados) < 4 or dados[0:2] != b"\xff\xd8":
        return jsonify({"erro": "Arquivo recebido não parece JPEG."}), 400

    agora = datetime.now()
    base = agora.strftime("foto_%Y%m%d_%H%M%S_%f")
    nome = base + ".jpg"
    caminho = os.path.join(PASTA_GALERIA, nome)

    # Segurança extra contra colisão de nome.
    contador = 1
    while os.path.exists(caminho):
        nome = f"{base}_{contador}.jpg"
        caminho = os.path.join(PASTA_GALERIA, nome)
        contador += 1

    try:
        with open(caminho, "wb") as arquivo:
            arquivo.write(dados)
            arquivo.flush()
            os.fsync(arquivo.fileno())
    except Exception as erro:
        print("ERRO SALVANDO FOTO:", erro, flush=True)
        return jsonify({"erro": "Falha ao salvar foto."}), 500

    tamanho = os.path.getsize(caminho)
    if tamanho != len(dados):
        try:
            os.remove(caminho)
        except Exception:
            pass
        return jsonify({"erro": "Foto foi salva incompleta."}), 500

    print(
        f"FOTO RECEBIDA: {nome} - {tamanho} bytes",
        flush=True
    )
    adicionar_log_esp32("OK", f"Foto recebida pelo servidor: {nome} ({tamanho} bytes).")


    # A IA é disparada SOMENTE por esta foto nova já salva e validada.
    if manual:
        with lock:
            if status_ia.get("estado") != "AGUARDANDO":
                os.remove(caminho)
                return jsonify({"erro": "Sistema ocupado."}), 409
            atualizar_status_ia("LENDO_FOTO", "🟣 IA LENDO A FOTO...", "Foto manual recebida.")
    threading.Thread(
        target=analisar_foto_nova_com_ia,
        args=(caminho, nome, manual),
        daemon=True
    ).start()

    return jsonify({
        "ok": True,
        "nome": nome,
        "tamanho": tamanho,
        "url": f"/galeria/{nome}"
    }), 201


@app.route("/api/galeria", methods=["GET"])
def api_galeria():
    try:
        nomes = [
            nome for nome in os.listdir(PASTA_GALERIA)
            if nome.lower().endswith((".jpg", ".jpeg"))
        ]

        # Mais novas primeiro.
        nomes.sort(
            key=lambda nome: os.path.getmtime(
                os.path.join(PASTA_GALERIA, nome)
            ),
            reverse=True
        )

        fotos = [
            {
                "nome": nome,
                "url": f"/galeria/{nome}"
            }
            for nome in nomes
        ]

        return jsonify({
            "ok": True,
            "quantidade": len(fotos),
            "fotos": fotos
        })

    except Exception as erro:
        print("ERRO LISTANDO GALERIA:", erro, flush=True)
        return jsonify({"erro": "Falha ao listar galeria."}), 500


@app.route("/galeria/baixar/<nome>", methods=["GET"])
def baixar_foto_galeria(nome):
    if not nome.lower().endswith((".jpg", ".jpeg")):
        return jsonify({"erro": "Formato de foto inválido."}), 404
    return send_from_directory(PASTA_GALERIA, nome, as_attachment=True, download_name=nome)


@app.route("/galeria/<path:nome>", methods=["GET"])
def arquivo_galeria(nome):
    return send_from_directory(PASTA_GALERIA, nome)

# =========================================================
# WEBSOCKET
# =========================================================

@sock.route("/ws-esp32")
def websocket_esp32(ws):
    global aguardando_resposta_menu, foto_sessao_atual, nome_foto_sessao_atual, quantidade_exercicios_sessao, gabarito_rapido_disponivel, texto_ultimo_gabarito, indice_audio_atual, id_audio_atual

    global esp_ws, reset_pendente, ultimo_sinal_esp

    print(
        "================================",
        flush=True
    )

    print(
        ">>> ESP32 WEBSOCKET CONECTADA <<<",
        flush=True
    )

    print(
        "================================",
        flush=True
    )

    with lock:
        anterior = esp_ws
        esp_ws = ws
        ultimo_sinal_esp = time.time()
    if anterior is not None and anterior is not ws:
        try:
            anterior.close()
        except Exception as erro:
            print("Falha ao fechar WebSocket anterior:", repr(erro), flush=True)
        adicionar_log_esp32("INFO", "Conexao anterior substituida pela nova ESP32.")
    adicionar_log_esp32("OK", "ESP32 conectada ao WebSocket do servidor.")

    try:

        # Um reset pedido offline tem prioridade sobre qualquer trabalho anterior.
        with lock:
            enviar_reset = reset_pendente
        if enviar_reset:
            with lock:
                reset_pendente = False
            ws.send("RESET_LIMPO")
            adicionar_log_esp32("AVISO", "RESET_LIMPO pendente enviado na reconexao.")
        else:
            ws.send("SERVIDOR_OK")

        while True:

            mensagem = ws.receive(timeout=60)

            if mensagem is None:
                adicionar_log_esp32("INFO", "WebSocket encerrado ou sem mensagens por 60 s.")
                break

            with lock:
                if esp_ws is not ws:
                    break
                ultimo_sinal_esp = time.time()

            print(
                "ESP32 -> SERVIDOR:",
                mensagem,
                flush=True
            )

            # LOG ENVIADO PELA ESP32
            if mensagem.startswith("LOG|"):
                partes_log = mensagem.split("|", 2)

                if len(partes_log) == 3:
                    adicionar_log_esp32(
                        partes_log[1],
                        partes_log[2]
                    )

                continue

            if mensagem in ("RESET_LIMPO_OK", "RESET_OK"):
                with lock:
                    reset_pendente = False
                adicionar_log_esp32("OK", "ESP32 confirmou reset limpo.")
                continue

            # PING

            if mensagem == "PING":

                ws.send("PONG")

            # PRONTO

            elif mensagem == "PRONTO":

                ws.send("PRONTO_OK")

            # ARQUIVO MANUAL SALVO NO SD
            elif mensagem.startswith("ARQUIVO_SD_SALVO|"):
                partes = mensagem.split("|", 2)
                arquivo_id = partes[1].strip() if len(partes) > 1 else ""
                nome = partes[2].strip() if len(partes) > 2 else ""

                with lock:
                    dados_arquivo = arquivos_sd.get(arquivo_id)
                    if dados_arquivo is not None:
                        dados_arquivo["salvo"] = True

                adicionar_log_esp32(
                    "OK",
                    f"ESP32 confirmou /downloads/{nome}."
                )
                continue

            # AUDIO RECEBIDO

            elif mensagem.startswith("AUDIO_RECEBIDO|"):

                partes = mensagem.split("|", 1)

                if len(partes) == 2:

                    audio_id = partes[1]

                    with lock:

                        if audio_id in audios and audios[audio_id].get("cancelado_reset"):
                            continue
                        if audio_id in audios:

                            audios[audio_id]["recebido"] = True
                            if audios[audio_id].get("progresso_download"):
                                audios[audio_id]["progresso_download"]["fim"] = time.monotonic()
                            audios[audio_id]["tentativas_recuperacao"] = 0

                    print(
                        ">>> WAV CONFIRMADO PELA ESP32:",
                        audio_id,
                        flush=True
                    )
                    adicionar_log_esp32("OK", f"ESP32 confirmou o áudio WAV {audio_id}.")
                    with lock:
                        esperando_menu_agora = aguardando_resposta_menu
                    if not esperando_menu_agora:
                        atualizar_status_ia("AGUARDANDO_REPRODUCAO", "🔊 AGUARDANDO REPRODUÇÃO", "WAV recebido; aguardando Bluetooth e reprodução.")
                    if esperando_menu_agora:
                        atualizar_status_ia(
                            "AGUARDANDO_ESCOLHA",
                            "👆 AGUARDANDO SUA ESCOLHA",
                            "O áudio chegou à ESP32. Depois que terminar, escolha nos 15 segundos."
                        )

            # AUDIO TERMINOU DE SER REPRODUZIDO NA ESP32
            elif mensagem.startswith("AUDIO_REPRODUZIDO|"):
                partes = mensagem.split("|", 1)
                audio_id = partes[1].strip() if len(partes) == 2 else ""

                with lock:
                    dados_audio = audios.get(audio_id)
                    if dados_audio is not None and dados_audio.get("cancelado_reset"):
                        continue
                    eh_menu = bool(dados_audio.get("menu", False)) if dados_audio else False

                    if dados_audio is not None:
                        dados_audio["reproduzido"] = True
                        dados_audio["reproduzido_em"] = time.time()

                adicionar_log_esp32(
                    "OK",
                    f"ESP32 confirmou reprodução completa do áudio {audio_id}."
                )

                # Áudio normal encerra o serviço.
                # Áudio de menu continua ocupado até chegar CLIQUES|n.
                if not eh_menu:
                    atualizar_status_ia(
                        "AGUARDANDO",
                        "⚪ IA AGUARDANDO",
                        "Áudio reproduzido. Aguardando uma nova foto."
                    )

                continue

            # ESCOLHA DE EXERCICIO PELOS CLIQUES
            elif mensagem.startswith(("CLIQUES|", "ESCOLHA_CONFIRMADA|")):
                if mensagem.startswith("ESCOLHA_CONFIRMADA|"):
                    partes_escolha = mensagem.split("|")
                    if len(partes_escolha) != 4 or not partes_escolha[2].isdigit() or not partes_escolha[3]:
                        adicionar_log_esp32("ERRO", "Pacote de escolha inválido.")
                        continue
                    _, audio_id, numero_cliques, token = partes_escolha
                    chave = (audio_id, token)
                    with lock:
                        duplicado = chave in escolhas_recebidas
                        dados = audios.get(audio_id)
                        valido = bool(dados and not dados.get("cancelado_reset"))
                        menu_valido = valido and audio_id == menu_audio_ativo and aguardando_resposta_menu
                        if not duplicado:
                            escolhas_recebidas[chave] = time.time()
                            if len(escolhas_recebidas) > 2000:
                                escolhas_recebidas.pop(next(iter(escolhas_recebidas)))
                            if valido:
                                dados["reproduzido"] = True
                                dados["reproduzido_em"] = time.time()
                    try:
                        ws.send("ACK_ESCOLHA|" + token)
                    except Exception as erro:
                        adicionar_log_esp32("AVISO", f"ACK falhou; ESP32 poderá repetir: {erro}")
                    if duplicado:
                        adicionar_log_esp32("INFO", "Escolha repetida; ACK reenviado sem executar novamente.")
                        continue
                    adicionar_log_esp32("OK", f"Registro após reconexão: áudio {audio_id} reproduzido; janela de 15 s encerrada; {numero_cliques} clique(s) salvo(s) no SD.")
                    if not menu_valido:
                        if valido and not dados.get("menu"):
                            atualizar_status_ia("AGUARDANDO", "⚪ IA AGUARDANDO", "Áudio reproduzido. Aguardando nova foto.")
                        else:
                            adicionar_log_esp32("AVISO", "Escolha recebida, mas menu não está ativo ou expirou.")
                        continue
                    mensagem = "CLIQUES|" + numero_cliques
                partes = mensagem.split("|", 1)
                try:
                    quantidade = int(partes[1]) if len(partes) == 2 else 0
                except ValueError:
                    quantidade = 0

                with lock:
                    servidor_esperava_menu = aguardando_resposta_menu

                # A ESP envia CLIQUES depois de TODO áudio.
                # Fora de um menu, isso não executa absolutamente nada.
                if not servidor_esperava_menu:
                    print(
                        f">>> CLIQUES|{quantidade} IGNORADO: SERVIDOR NAO AGUARDAVA MENU <<<",
                        flush=True
                    )
                    adicionar_log_esp32(
                        "INFO",
                        f"CLIQUES|{quantidade} recebido fora de menu; ignorado."
                    )
                    continue

                # Uma resposta foi recebida para o menu atual.
                with lock:
                    aguardando_resposta_menu = False

                if quantidade <= 0:
                    with lock:
                        exercicios_atuais.clear()
                        audios_exercicios_sessao.clear()
                        indice_audio_atual = 0
                        id_audio_atual = None
                        texto_ultimo_gabarito = None
                        foto_sessao_atual = None
                        nome_foto_sessao_atual = None
                        quantidade_exercicios_sessao = 0
                        gabarito_rapido_disponivel = False
                    print(">>> SESSAO ENCERRADA: CLIQUES|0 <<<", flush=True)
                    adicionar_log_esp32(
                        "OK",
                        "15 s sem clique: sessão encerrada e exercícios apagados."
                    )
                    atualizar_status_ia(
                        "AGUARDANDO",
                        "⚪ IA AGUARDANDO",
                        "Sessão encerrada. Aguardando uma nova foto."
                    )
                    continue

                with lock:
                    caminho_foto = foto_sessao_atual
                    nome_foto = nome_foto_sessao_atual
                    total = quantidade_exercicios_sessao
                    permite_gabarito = gabarito_rapido_disponivel

                if not caminho_foto or not os.path.exists(caminho_foto):
                    adicionar_log_esp32("ERRO", "Não existe foto original ativa para esta sessão.")
                    continue

                # No menu inicial, 1..N escolhem exercicios.
                # Depois de uma resolucao, 1 repete o WAV atual;
                # 2+ sao os demais exercicios na ordem da foto.
                with lock:
                    atual = indice_audio_atual
                    audio_para_repetir = id_audio_atual
                    opcoes_atuais = [dict(item) for item in exercicios_atuais]
                if atual:
                    if quantidade == 1:
                        if audio_para_repetir and reenviar_audio_da_sessao(audio_para_repetir):
                            continue
                        adicionar_log_esp32("ERRO", "Audio atual indisponivel para repeticao.")
                        continue
                    destinos = opcoes_menu(opcoes_atuais, permite_gabarito, atual)
                    indice_destino = quantidade - 2
                    if indice_destino < 0 or indice_destino >= len(destinos):
                        adicionar_log_esp32("AVISO", f"Escolha {quantidade} invalida no menu atual.")
                        with lock:
                            aguardando_resposta_menu = True
                        continue
                    tipo_destino, indice_escolhido, _ = destinos[indice_destino]
                    quantidade = total + 1 if tipo_destino == "gabarito" else indice_escolhido

                if permite_gabarito and quantidade == total + 1:
                    with lock:
                        opcoes_gabarito = [dict(item) for item in exercicios_atuais]
                    atualizar_status_ia("RESOLVENDO", "🟣 IA PREPARANDO GABARITO RÁPIDO...", "Conferindo as alternativas diretamente na foto original.")
                    adicionar_log_esp32("INFO", "Gabarito rápido selecionado; conferindo todas as questões na foto.")

                    def gerar_gabarito_rapido(caminho_imagem, opcoes):
                        try:
                            with open(caminho_imagem, "rb") as arquivo:
                                imagem_b64 = base64.b64encode(arquivo.read()).decode("ascii")
                            numeros = [str(item.get("numero", "")).strip() for item in opcoes]
                            pedido = (
                                "Confira a FOTO ORIGINAL e resolva TODAS as questões objetivas "
                                "da lista de números: " + ", ".join(numeros) + ". "
                                "Leia os enunciados e alternativas completos. Não adivinhe. "
                                "Retorne UMA LINHA por questão, na mesma ordem, SOMENTE neste formato: "
                                "EXERCICIO <numero>: LETRA <A/B/C/D/E> ou EXERCICIO <numero>: ILEGIVEL. "
                                "Use ILEGIVEL se não puder determinar a alternativa com segurança. "
                                "Não inclua justificativas, outras questões ou textos adicionais."
                            )
                            resposta = openai_client.responses.create(model=OPENAI_MODEL, input=[{
                                "role": "user", "content": [
                                    {"type": "input_text", "text": pedido},
                                    {"type": "input_image", "image_url": "data:image/jpeg;base64," + imagem_b64}
                                ]
                            }])
                            import re
                            bruto = (resposta.output_text or "").strip()
                            linhas = {}
                            for numero, resultado in re.findall(
                                r"(?im)^\s*EXERCICIO\s+([A-Za-z0-9._-]+)\s*:\s*(LETRA\s+[A-E]|ILEGIVEL)\s*$", bruto
                            ):
                                if numero not in linhas:
                                    linhas[numero] = resultado.upper().strip()
                            partes = []
                            for numero in numeros:
                                resultado = linhas.get(numero, "ILEGIVEL")
                                if resultado.startswith("LETRA "):
                                    partes.append(f"Exercício {numero}, letra {resultado[-1]}.")
                                else:
                                    partes.append(f"Exercício {numero}, não consegui determinar a alternativa com segurança.")
                            texto_gabarito = "Gabarito rápido. " + " ".join(partes)
                            with lock:
                                global texto_ultimo_gabarito
                                texto_ultimo_gabarito = texto_gabarito
                            texto_com_menu = (texto_gabarito + " Agora você pode escolher novamente. "
                                + texto_menu_exercicios(opcoes, incluir_gabarito=True, atual=-1))
                            audio_gabarito = criar_e_enviar_audio_ia(texto_com_menu, menu=True, velocidade=1.0)
                            if audio_gabarito:
                                with lock:
                                    global indice_audio_atual, id_audio_atual
                                    indice_audio_atual = -1
                                    id_audio_atual = audio_gabarito
                            else:
                                atualizar_status_ia("ERRO", "🔴 FALHA NO GABARITO", "Não foi possível enviar o áudio.")
                        except Exception as erro:
                            adicionar_log_esp32("ERRO", f"Falha no gabarito rápido: {erro}")
                            atualizar_status_ia("ERRO", "🔴 ERRO NO GABARITO", "Falha ao conferir a foto.")

                    threading.Thread(target=gerar_gabarito_rapido, args=(caminho_foto, opcoes_gabarito), daemon=True).start()
                    continue

                if quantidade > total:
                    with lock:
                        aguardando_resposta_menu = True
                    adicionar_log_esp32(
                        "AVISO",
                        f"Escolha {quantidade} inválida; existem {total} exercício(s) nesta foto."
                    )
                    continue

                with lock:
                    opcoes_exercicios = [dict(item) for item in exercicios_atuais]
                    exercicio_escolhido = dict(opcoes_exercicios[quantidade - 1])

                numero_real = str(exercicio_escolhido.get("numero", quantidade)).strip()

                adicionar_log_esp32(
                    "OK",
                    f"Opção {quantidade} selecionada; corresponde ao exercício {numero_real}. IA relendo diretamente a foto original."
                )
                atualizar_status_ia(
                    "RESOLVENDO",
                    f"🟣 IA RESOLVENDO EXERCÍCIO {numero_real}...",
                    "Estou relendo a foto original e preparando a resolução guiada."
                )

                def resolver_exercicio_guiado_da_foto(numero, caminho_imagem, nome_imagem, opcoes_exercicios, indice_opcao):
                    try:
                        with open(caminho_imagem, "rb") as arquivo:
                            imagem_b64 = base64.b64encode(arquivo.read()).decode("ascii")

                        # Captura o material ativo no momento da resolução.
                        arquivo_base_id = material_base_file_id

                        # Enunciado já extraído na primeira leitura da foto.
                        enunciado_exercicio = ""
                        for item_exercicio in opcoes_exercicios:
                            if str(item_exercicio.get("numero", "")).strip() == str(numero).strip():
                                enunciado_exercicio = str(item_exercicio.get("enunciado", "")).strip()
                                break

                        # Decide automaticamente se é objetiva ou resposta escrita/cálculo.
                        resposta_tipo = openai_client.responses.create(
                            model=OPENAI_MODEL,
                            input=[{
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": (
                                            f"Classifique SOMENTE o exercício {numero}. "
                                            "Responda apenas OBJETIVA ou ESCRITA. "
                                            "OBJETIVA: múltipla escolha ou alternativas para marcar, inclusive questões teóricas A, B, C, D, E. "
                                            "ESCRITA: cálculo desenvolvido, matemática, física, discursiva, texto, demonstração ou resposta que precisa ser desenvolvida."
                                        )
                                    },
                                    {
                                        "type": "input_image",
                                        "image_url": "data:image/jpeg;base64," + imagem_b64
                                    }
                                ]
                            }]
                        )
                        tipo_exercicio = (resposta_tipo.output_text or "ESCRITA").strip().upper()
                        eh_objetiva = "OBJETIVA" in tipo_exercicio
                        velocidade_audio = 1.0 if eh_objetiva else 0.55
                        adicionar_log_esp32(
                            "INFO",
                            f"Exercício {numero}: {'OBJETIVA' if eh_objetiva else 'ESCRITA'}; áudio {velocidade_efetiva(velocidade_audio) if not eh_objetiva else velocidade_audio}x."
                        )

                        conteudo_ia = [
                                    {
                                        "type": "input_text",
                                        "text": prompt_ditado_exercicio(numero)
                                    }
                        ]

                        if eh_objetiva:
                            conteudo_ia[0]["text"] = (
                                f"Observe novamente esta imagem original e responda SOMENTE o exercício {numero}. "
                                "Leia tudo DIRETAMENTE DA FOTO e confira cuidadosamente antes de responder. "
                                "É uma questão objetiva. Identifique a alternativa correta e copie SOMENTE o texto da alternativa correta, fiel à foto. "
                                "Responda em uma única linha no formato exato: LETRA: B | TEXTO: texto integral da alternativa B. "
                                "Não dê explicações, justificativas, nem mencione outras alternativas. "
                                "Não repita o enunciado, pois ele será lido separadamente antes da resposta. "
                                "Não use guia de escrita linha por linha, markdown, tabelas ou comandos LaTeX. "
                                "Não invente informação ilegível e não responda outros exercícios."
                            )

                        if arquivo_base_id:
                            conteudo_ia.append({
                                "type": "input_file",
                                "file_id": arquivo_base_id
                            })

                        conteudo_ia.append({
                            "type": "input_image",
                            "image_url": "data:image/jpeg;base64," + imagem_b64
                        })

                        # A foto continua sendo a fonte do enunciado. O material-base
                        # serve para método, notação, exemplos e padrão de resolução.
                        if arquivo_base_id:
                            conteudo_ia[0]["text"] += (
                                " MATERIAL-BASE: há um arquivo de referência anexado. "
                                "Use-o prioritariamente como base para o método, a notação, a organização e o padrão da resolução. "
                                "Procure nele exemplos ou procedimentos compatíveis com este exercício. "
                                "Não invente conteúdo que não esteja legível na foto e não troque o enunciado pelo material-base. "
                            )

                        if eh_objetiva:
                            resposta = openai_client.responses.create(
                                model=OPENAI_MODEL,
                                input=[{"role": "user", "content": conteudo_ia}]
                            )
                            resolucao = (resposta.output_text or "").strip()
                        else:
                            indice_galeria = next((i for i, item in enumerate(opcoes_exercicios, 1)
                                if str(item.get("numero", "")).strip().upper() == str(numero).strip().upper()), 1)
                            escrita_aprovada = obter_resolucao_compartilhada(
                                nome_imagem, numero, "data:image/jpeg;base64," + imagem_b64,
                                arquivo_base_id, indice_galeria)
                            resolucao = narrar_texto_aprovado(escrita_aprovada)
                        if not resolucao:
                            resolucao = "Não consegui gerar a resolução deste exercício pela imagem."

                        if eh_objetiva:
                            import re
                            # Extrai somente a letra e o texto da alternativa escolhida.
                            padrao = re.fullmatch(
                                r"\s*LETRA\s*:\s*([A-E])\s*\|\s*TEXTO\s*:\s*(.+?)\s*",
                                resolucao, flags=re.IGNORECASE | re.DOTALL
                            )
                            if not padrao:
                                adicionar_log_esp32("ERRO", f"Resposta objetiva {numero} fora do formato; audio nao enviado para evitar resposta incorreta.")
                                atualizar_status_ia("ERRO", "🔴 RESPOSTA NÃO VALIDADA", "Não consegui confirmar a letra e o texto da alternativa.")
                                return
                            letra = padrao.group(1).upper()
                            texto_alternativa = padrao.group(2).strip()
                            # O campo enunciado extraido pode conter alternativas; retira-as da leitura.
                            pergunta = re.split(r"(?im)(?:^|\n)\s*(?:alternativas\s*:\s*)?(?:[A-E]\s*[)\.\-:]\s+)", enunciado_exercicio, maxsplit=1)[0].strip()
                            texto_final = (f"Exercício {numero}. {pergunta}. " if pergunta else f"Exercício {numero}. ")
                            texto_final += f"Resposta correta é a letra {letra}. {texto_alternativa}. "
                            texto_final += "Agora escolha outro exercício, ou repita este. " + texto_menu_exercicios(opcoes_exercicios, incluir_gabarito=permite_gabarito, atual=indice_opcao)
                        else:
                            abertura_audio = f"Exercício {numero}. "  # Não reler enunciado: priorizar resolução curta.
                            texto_final = (abertura_audio + "Resolução. " + resolucao + " "
                                           "Agora você pode escolher novamente. "
                                           + texto_menu_exercicios(opcoes_exercicios, incluir_gabarito=permite_gabarito, atual=indice_opcao))
                        # Todo áudio de exercício já termina com o menu da mesma foto.
                        # Um clique repete; os demais são anunciados na ordem dinâmica.
                        if eh_objetiva:
                            audio_gerado = criar_e_enviar_audio_ia(texto_final, menu=True, velocidade=velocidade_audio)
                        else:
                            texto_resolucao = abertura_audio + "Resolução. " + resolucao
                            menu_final = "Agora você pode escolher novamente. " + texto_menu_exercicios(opcoes_exercicios, incluir_gabarito=permite_gabarito, atual=indice_opcao)
                            audio_gerado = criar_e_enviar_audio_ia(texto_resolucao, menu=True, velocidade=velocidade_audio,
                                resolucao=True, texto_menu_final=menu_final, velocidade_menu=0.6)
                        if audio_gerado:
                            with lock:
                                global indice_audio_atual, id_audio_atual
                                audios_exercicios_sessao[indice_opcao] = audio_gerado
                                indice_audio_atual = indice_opcao
                                id_audio_atual = audio_gerado
                        else:
                            atualizar_status_ia("ERRO", "🔴 FALHA NO ÁUDIO", "Não foi possível enviar a resposta à ESP32.")

                    except Exception as erro:
                        print(">>> ERRO AO RESOLVER PELA FOTO:", repr(erro), flush=True)
                        adicionar_log_esp32(
                            "ERRO",
                            f"Falha ao resolver exercício {numero} pela foto {nome_imagem}: {erro}"
                        )
                        atualizar_status_ia("ERRO", "🔴 ERRO NA RESOLUÇÃO", "Falha ao resolver exercício; sistema será liberado automaticamente.")

                threading.Thread(
                    target=resolver_exercicio_guiado_da_foto,
                    args=(numero_real, caminho_foto, nome_foto, opcoes_exercicios, quantidade),
                    daemon=True
                ).start()

    except Exception as erro:

        print(
            "ERRO WEBSOCKET:",
            erro,
            flush=True
        )

    finally:
        with lock:
            era_atual = esp_ws is ws
            if era_atual:
                esp_ws = None
        try:
            ws.close()
        except Exception:
            pass
        if era_atual:
            adicionar_log_esp32("AVISO", "WebSocket da ESP32 desconectado. Operacoes pendentes preservadas para recuperacao.")
        else:
            print("WebSocket antigo encerrado; nova conexao preservada.", flush=True)


# =========================================================
# LABORATÓRIO DE TREINAMENTO: ISOLADO DA ESP32
# =========================================================
# Mostra a resolução matemática e o texto exato que seria falado.
# A prévia TTS é gerada apenas no navegador, sem transmitir à ESP32.
TREINADOR_MAX_BYTES = 12 * 1024 * 1024

TREINADOR_HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Laboratório de treinamento da IA</title>
<style>
body{background:#0d1117;color:#e6edf3;font-family:Arial,sans-serif;margin:0;padding:25px}
main{max-width:950px;margin:auto}.painel{background:#161b22;border:1px solid #30363d;border-radius:14px;padding:22px;margin:15px 0}
a{color:#58a6ff}button{background:#238636;color:white;border:0;padding:12px 17px;border-radius:8px;cursor:pointer;font-weight:bold}
button:disabled{opacity:.5;cursor:wait}input,textarea{background:#0d1117;border:1px solid #484f58;color:#fff;padding:10px;border-radius:7px;max-width:100%}
textarea{width:100%;min-height:160px;box-sizing:border-box;line-height:1.55}pre{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.55;background:#0d1117;padding:16px;border-radius:8px}
small{color:#8b949e}img{max-width:100%;max-height:280px;object-fit:contain}audio{width:100%;margin-top:12px}
</style></head><body><main><p><a href="/">← Voltar ao servidor</a></p><h1>🧪 Laboratório de treinamento da IA</h1>
<p>Envie uma foto, confira a resolução escrita e veja o roteiro <strong>exato</strong> que será entregue à voz. Nada é enviado à ESP32.</p>
<section class="painel"><form id="form"><label>Imagem do exercício (JPG, PNG ou WEBP)</label><p><input type="file" id="imagem" accept="image/jpeg,image/png,image/webp" required></p>
<p><img id="preview" style="display:none" alt="Imagem escolhida"></p>
<label>Número ou item a resolver (opcional): <input id="numero" placeholder="Ex.: 1 ou 1a" style="width:150px"></label>
<p><button id="resolver" type="submit">Resolver e mostrar narração</button></p></form><div id="estado" role="status"></div></section>
<section id="resultado" style="display:none">
<div class="painel"><h2>1. Resolução em imagem</h2><small>Frações verticais e cálculos diretos, sem passos triviais repetidos. PNG gerado no servidor.</small><p><a id="baixarImagem" href="#">Abrir imagem em tamanho original</a></p><img id="imagemResolucao" alt="Resolução matemática renderizada" style="display:block;max-height:none;width:100%;height:auto;background:white;border-radius:8px"></div>
<div class="painel"><h2>Resolução em texto (cópia)</h2><pre id="escrita"></pre></div>
<div class="painel"><h2>Correção do padrão da IA</h2>
<small>Se a resolução estiver diferente do esperado, cole a versão correta e registre o erro. Os exemplos aprovados serão usados nas próximas questões, inclusive da ESP32.</small>
<p><label>Resolução esperada</label><textarea id="esperada" placeholder="Cole aqui a resolução corrigida e aprovada"></textarea></p>
<p><label>O que a IA fez de errado?</label><textarea id="erroTreino" style="min-height:75px" placeholder="Ex.: pulou derivadas, repetiu fórmula geral, criou passo desnecessário"></textarea></p>
<p><button id="salvarExemplo" type="button">💾 Salvar exemplo aprovado</button> <span id="estadoExemplo"></span></p></div>
<div class="painel"><h2>2. Texto que a IA enviaria ao áudio</h2><small>Texto literal do ditado matemático, depois da revisão. Edite para experimentar ajustes.</small>
<textarea id="fala" spellcheck="false"></textarea><p><button id="ouvir" type="button">▶ Gerar prévia de áudio</button> <button id="copiar" type="button">Copiar texto</button></p><div id="statusAudio"></div><audio id="player" controls style="display:none"></audio></div>
</section></main><script>
const form=document.getElementById('form'),imagem=document.getElementById('imagem'),preview=document.getElementById('preview');
let audioUrl=null;
const visorTreino = document.createElement('dialog');
visorTreino.style.cssText = 'width:95%;max-width:1200px;max-height:90vh;overflow:auto;background:#161b22;color:white;border:1px solid #484f58;border-radius:12px;';
const voltarTreino = document.createElement('button'); voltarTreino.textContent = '← VOLTAR';
const fotoTreino = document.createElement('img'); fotoTreino.style.cssText = 'display:block;width:100%;max-height:none;height:auto;margin-top:12px;background:white;';
visorTreino.append(voltarTreino,fotoTreino); document.body.appendChild(visorTreino);
voltarTreino.onclick = () => visorTreino.close();
function ampliarTreino(url) { if(url && !visorTreino.open) { fotoTreino.src=url; visorTreino.showModal(); visorTreino.scrollTop=0; } }
document.getElementById('baixarImagem').onclick = e => { e.preventDefault(); ampliarTreino(document.getElementById('imagemResolucao').src); };
document.getElementById('imagemResolucao').onclick = () => ampliarTreino(document.getElementById('imagemResolucao').src);
imagem.addEventListener('change',()=>{if(imagem.files[0]){preview.src=URL.createObjectURL(imagem.files[0]);preview.style.display='block'}});
form.addEventListener('submit',async ev=>{ev.preventDefault();const btn=document.getElementById('resolver');btn.disabled=true;document.getElementById('estado').textContent='Analisando imagem, resolvendo e revisando...';document.getElementById('resultado').style.display='none';
try{const dados=new FormData();dados.append('imagem',imagem.files[0]);dados.append('numero',document.getElementById('numero').value);
const resp=await fetch('/api/treinador/resolver',{method:'POST',body:dados});const json=await resp.json();if(!resp.ok)throw Error(json.erro||'Falha');
document.getElementById('escrita').textContent=json.escrita;document.getElementById('imagemResolucao').src=json.imagem_url;document.getElementById('baixarImagem').href=json.imagem_url;document.getElementById('fala').value=json.narracao;document.getElementById('resultado').style.display='block';document.getElementById('estado').textContent='Pronto. Confira o texto e gere a prévia quando quiser.';
}catch(e){document.getElementById('estado').textContent='Erro: '+e.message}finally{btn.disabled=false}});
document.getElementById('salvarExemplo').onclick=async()=>{
const esperado=document.getElementById('esperada').value.trim(),erro=document.getElementById('erroTreino').value.trim();
const status=document.getElementById('estadoExemplo');
if(!esperado){status.textContent='Preencha a resolução esperada.';return;}
try{const r=await fetch('/api/treinador/exemplos',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({esperada:esperado,erro})});
const j=await r.json();if(!r.ok)throw Error(j.erro||'Falha');status.textContent='Exemplo salvo. Total: '+j.total;
}catch(e){status.textContent='Erro: '+e.message;}};
document.getElementById('copiar').onclick=async()=>{await navigator.clipboard.writeText(document.getElementById('fala').value)};
document.getElementById('ouvir').onclick=async()=>{const btn=document.getElementById('ouvir');btn.disabled=true;document.getElementById('statusAudio').textContent='Gerando voz...';
try{const resp=await fetch('/api/treinador/audio',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({texto:document.getElementById('fala').value})});if(!resp.ok){const j=await resp.json();throw Error(j.erro||'Erro na voz')}
if(audioUrl)URL.revokeObjectURL(audioUrl);audioUrl=URL.createObjectURL(await resp.blob());const player=document.getElementById('player');player.src=audioUrl;player.style.display='block';document.getElementById('statusAudio').textContent='Áudio pronto.';await player.play().catch(()=>{});
}catch(e){document.getElementById('statusAudio').textContent='Erro: '+e.message}finally{btn.disabled=false}};
</script></body></html>"""

@app.route('/treinador', methods=['GET'])
def pagina_treinador():
    return render_template_string(TREINADOR_HTML)

@app.route('/api/treinador/resolver', methods=['POST'])
def treinador_resolver():
    if openai_client is None:
        return jsonify({'erro':'OPENAI_API_KEY não configurada.'}), 503
    arquivo = request.files.get('imagem')
    if arquivo is None:
        return jsonify({'erro':'Selecione uma imagem.'}), 400
    dados = arquivo.read(TREINADOR_MAX_BYTES + 1)
    if not dados or len(dados) > TREINADOR_MAX_BYTES:
        return jsonify({'erro':'Imagem vazia ou maior que 12 MB.'}), 400
    tipo = arquivo.mimetype
    assinaturas = {'image/jpeg':dados[:3]==b'\xff\xd8\xff', 'image/png':dados[:8]==b'\x89PNG\r\n\x1a\n', 'image/webp':dados[8:12]==b'WEBP' and dados[:4]==b'RIFF'}
    if not assinaturas.get(tipo, False):
        return jsonify({'erro':'Envie uma imagem JPG, PNG ou WEBP válida.'}), 400
    numero = (request.form.get('numero') or '').strip()[:30]
    if not numero: numero = 'visível na imagem'
    imagem_url = 'data:'+tipo+';base64,'+base64.b64encode(dados).decode('ascii')
    try:
        escrita = resolver_texto_aprovado(numero, imagem_url, material_base_file_id)
        linhas_validadas = []
        imagem_resolucao = _criar_png_resolucao(escrita, f'Exercício {numero}', linhas_validadas=linhas_validadas)
        narracao = narrar_texto_aprovado('\n'.join(linhas_validadas))
        return jsonify({'ok':True,'escrita':escrita,'narracao':narracao,'imagem_url':imagem_resolucao})
    except ValueError as erro:
        return jsonify({'erro':str(erro)}), 422
    except Exception as erro:
        app.logger.exception('Erro no laboratório de treinamento')
        return jsonify({'erro':'Falha ao consultar a IA: '+str(erro)}), 502

@app.route('/api/treinador/exemplos', methods=['POST'])
def treinador_salvar_exemplo():
    corpo = request.get_json(silent=True) or {}
    esperada = str(corpo.get('esperada', '')).strip()
    erro = str(corpo.get('erro', '')).strip()
    if not 20 <= len(esperada) <= 10000 or len(erro) > 2000:
        return jsonify({'erro':'Resolução esperada: 20 a 10000 caracteres; erro: até 2000.'}), 400
    with exemplos_lock:
        exemplos = carregar_exemplos_aprovados()
        exemplos.append({'esperada':esperada, 'erro':erro, 'criado_em':datetime.now().isoformat()})
        exemplos = exemplos[-30:]
        temporario = ARQUIVO_EXEMPLOS + '.tmp'
        with open(temporario,'w',encoding='utf-8') as f:
            json.dump(exemplos,f,ensure_ascii=False,indent=2)
        os.replace(temporario,ARQUIVO_EXEMPLOS)
    return jsonify({'ok':True,'total':len(exemplos)})

@app.route('/api/treinador/audio', methods=['POST'])
def treinador_audio():
    if openai_client is None:
        return jsonify({'erro':'OPENAI_API_KEY não configurada.'}), 503
    corpo=request.get_json(silent=True) or {}
    texto=str(corpo.get('texto','')).strip()
    if not texto or len(texto)>18000:
        return jsonify({'erro':'Texto vazio ou muito longo (máximo 18 mil caracteres).'}), 400
    try:
        # Prévia separada: não entra na galeria de áudio nem envia via WebSocket.
        import tempfile
        from io import BytesIO
        with tempfile.TemporaryDirectory(dir=AUDIO_DIR) as pasta:
            wav = os.path.join(pasta, "previa.wav")
            gerar_wav_tts(texto, wav)
            resultado = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", wav, "-f", "mp3", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=True)
        return send_file(BytesIO(resultado.stdout),mimetype='audio/mpeg',download_name='previa_treinador.mp3')
    except Exception as erro:
        app.logger.exception('Erro no TTS de treinamento')
        return jsonify({'erro':'Falha ao gerar a voz: '+str(erro)}), 502

# =========================================================
# EXECUÇÃO LOCAL
# =========================================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=5000
    )
