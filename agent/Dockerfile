# Voice agent (local, no API keys):
#   v1/v2 call_me.py     Piper TTS (+ Ollama client) + call files for Asterisk
#   v3    agent_server.py FastAGI conversation: faster-whisper + Ollama + Piper
FROM python:3.12-slim

# sox: resample Piper's 22 kHz output to 8 kHz mono for Asterisk
# tzdata: date and time of the system prompts in the TZ of .env
RUN apt-get update \
 && apt-get install -y --no-install-recommends sox tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir piper-tts==1.3.0 faster-whisper==1.2.1

# Piper voices, downloaded at build time: Spanish (Spain) and Romanian (v3, 801)
ARG PIPER_VOICE=es_ES-davefx-medium
ARG PIPER_VOICE_RO=ro_RO-mihai-medium
ENV PIPER_VOICE=${PIPER_VOICE} \
    PIPER_VOICE_RO=${PIPER_VOICE_RO} \
    PIPER_DATA_DIR=/opt/piper-voices
RUN python -m piper.download_voices --download-dir "$PIPER_DATA_DIR" "$PIPER_VOICE" "$PIPER_VOICE_RO" \
 && test -f "$PIPER_DATA_DIR/$PIPER_VOICE.onnx" && test -f "$PIPER_DATA_DIR/$PIPER_VOICE_RO.onnx"

# Whisper models for speech-to-text, downloaded at build time (CPU, int8):
# one for Spanish (800) and one for Romanian (801)
ARG WHISPER_MODEL=base
ARG WHISPER_MODEL_RO=small
ENV WHISPER_MODEL=${WHISPER_MODEL} \
    WHISPER_MODEL_RO=${WHISPER_MODEL_RO} \
    WHISPER_DIR=/opt/whisper \
    HF_HUB_OFFLINE=1
RUN HF_HUB_OFFLINE=0 python -c "from faster_whisper import WhisperModel; \
[WhisperModel(m, device='cpu', compute_type='int8', download_root='$WHISPER_DIR') \
 for m in {'$WHISPER_MODEL', '$WHISPER_MODEL_RO'}]"

WORKDIR /app
COPY agentlib.py call_me.py agent_server.py followup.py ./

# Build-time checks: the voice produces 8 kHz mono WAV, and Whisper
# understands that voice after the 8 kHz "phone line" conversion
RUN python call_me.py --selftest && python agent_server.py --selftest

CMD ["python", "call_me.py", "--help"]
