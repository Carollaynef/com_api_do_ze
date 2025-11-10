# ia_adapter.py
"""
Adapter que integra o PARA_FEBRACE com sua IA local (endpoint /reconhecer).
Ele usa request_json_safe (se importado do app) ou faz requisição direta.
Retorna dicionário com keys compatíveis com o 'consumer' do app.
"""

import os
import base64
import requests

IA_URL = os.getenv("IA_URL", "http://127.0.0.1:5000/reconhecer")
# Ajuste TIMEOUT se necessário
REQUEST_TIMEOUT = 20

def post_to_ia(image_base64):
    """
    Envia a imagem (base64 string, sem prefixo data:) para a IA.
    Espera que a IA retorne JSON no formato usado em ia_api.py.
    Retorna o JSON bruto da IA.
    """
    try:
        payload = {"imagem": image_base64}
        resp = requests.post(IA_URL, json=payload, timeout=REQUEST_TIMEOUT)
        try:
            return resp.json()
        except ValueError:
            return {"error": f"IA retornou texto não-JSON: {resp.text[:500]}", "status_code": resp.status_code}
    except requests.exceptions.RequestException as e:
        return {"error": f"Falha de conexão com IA: {e}"}

def normalize_ia_response(raw):
    """
    Normaliza a resposta da IA para um formato que o app espera.
    Saída esperada em /chamada_webcam: um objeto que contenha:
      - 'status' : 'ok'|'error'|'nao_detectado'
      - se ok: 'nome', 'confidence' (0..100), 'distance' (se disponível), 'face_area' (x,y,w,h)
    A sua ia_api.py retorna:
       {"status":"sucesso", "identidade":<nome>, "distancia": <float|None>,
        "facial_area": {x,y,w,h}, "confiança": <float>}
    Vamos mapear isso apropriadamente.
    """
    if not isinstance(raw, dict):
        return {"status": "error", "message": "Resposta da IA em formato inesperado", "raw": raw}

    if raw.get("error"):
        return {"status": "error", "message": raw.get("error"), "raw": raw}

    # detectar erro/aviso do endpoint
    st = raw.get("status") or raw.get("estado") or ""
    if st and st.lower() != "sucesso":
        # pode ser "erro" ou outras mensagens
        msg = raw.get("mensagem") or raw.get("message") or ""
        return {"status": "error", "message": msg or st, "raw": raw}

    # Caso sem rosto detectado
    identidade = raw.get("identidade") or raw.get("identity") or raw.get("identificador")
    if identidade in (None, "", "Nenhum rosto detectado"):
        return {"status": "nao_detectado", "message": "Nenhum rosto detectado", "raw": raw}

    distancia = raw.get("distancia")  # expected float, lower = better
    face_area = raw.get("facial_area") or raw.get("area")
    # confidence fallback: prefer 'distancia' mapped to 0..100, se não, 'confiança'
    confidence_pct = None
    if distancia is not None:
        try:
            d = float(distancia)
            # distancia reduzida => similaridade alta. mapeia (1 - d)*100
            confidence_pct = max(0.0, min(100.0, (1.0 - d) * 100.0))
        except Exception:
            confidence_pct = None

    if confidence_pct is None and raw.get("confiança") is not None:
        try:
            c = float(raw.get("confiança"))
            # se 'confiança' vier em 0..1, transformamos para 0..100; se já for 0..100, limitamos
            if c <= 1.5:
                confidence_pct = c * 100.0
            else:
                confidence_pct = c
            confidence_pct = max(0.0, min(100.0, confidence_pct))
        except Exception:
            confidence_pct = None

    return {
        "status": "ok",
        "nome": identidade,
        "distance": distancia,
        "confidence": confidence_pct,
        "face_area": face_area,
        "raw": raw
    }
