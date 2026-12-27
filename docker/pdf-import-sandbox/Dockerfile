# The sandbox the PDF repair agent works in (docs/specs/sig-246-round1-local-repair-hld.md §5).
# It holds no keys and needs no network at run time. Build it with
# scripts/build_pdf_import_sandbox_local.sh: it also passes the backend's engraver, as "engraver".

# Verovio's music font, as a font file. The version is the one installed below.
FROM python:3.11-slim-bookworm AS music-font
RUN pip install --no-cache-dir verovio==6.4.1 fonttools==4.60.1 brotli==1.2.0
COPY leipzig.py /
RUN python /leipzig.py /Leipzig.ttf

FROM python:3.11-slim-bookworm

# The fonts are for the engraving the agent looks at: words in most scripts, then Chinese, Japanese and Korean.
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils librsvg2-bin fontconfig fonts-dejavu-core fonts-noto-cjk \
 && rm -rf /var/lib/apt/lists/*
COPY --from=music-font /Leipzig.ttf /usr/local/share/fonts/
RUN fc-cache -f

RUN pip install --no-cache-dir \
      music21==10.5.2 verovio==6.4.1 pypdfium2==5.15.2 lxml opencv-python-headless pillow numpy

RUN useradd --create-home --uid 1000 appuser \
 && mkdir -p /workspace && chown appuser:appuser /workspace
COPY runner.py picture.py /opt/runner/
COPY --from=engraver engrave.py /opt/runner/

USER appuser
WORKDIR /workspace
ENV PORT=8080 WORKSPACE=/workspace MPLCONFIGDIR=/tmp
EXPOSE 8080
CMD ["python", "/opt/runner/runner.py"]
