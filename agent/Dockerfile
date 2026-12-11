# Voice agent: Piper TTS + Ollama client (local, no API keys) + call files for Asterisk
FROM python:3.12-slim

# sox: resample Piper's 22 kHz output to 8 kHz mono for Asterisk
RUN apt-get update \
 && apt-get install -y --no-install-recommends sox \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir piper-tts==1.3.0

# Spanish (Spain) voice, downloaded at build time
ARG PIPER_VOICE=es_ES-davefx-medium
ENV PIPER_VOICE=${PIPER_VOICE} \
    PIPER_DATA_DIR=/opt/piper-voices
RUN python -m piper.download_voices --download-dir "$PIPER_DATA_DIR" "$PIPER_VOICE" \
 && test -f "$PIPER_DATA_DIR/$PIPER_VOICE.onnx"

WORKDIR /app
COPY call_me.py .

# Build-time check: the voice loads and produces 8 kHz mono WAV
RUN python call_me.py --selftest

CMD ["python", "call_me.py", "--help"]
