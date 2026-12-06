# =============================================================================
# frontend-pwa — PWA Offline-First (HTML5 + CSS + Vanilla JS)
#
# Multi-stage enxuto (ADR-010 / Issue #54):
#   - Estágio `assets`: seleciona e valida estritamente os artefatos estáticos
#     (exclui README, Dockerfile e arquivos auxiliares).
#   - Estágio `final`: nginx:1.27-alpine (~5-10 MB RAM, zero Node.js em runtime),
#     otimizado para a EC2 t3.micro (1 GB RAM + 2 GB Swap).
# =============================================================================

# --- Estágio 1: seleção e validação dos artefatos estáticos ---
FROM alpine:3.21 AS assets

WORKDIR /dist

COPY index.html manifest.json sw.js styles.css ./
COPY icons/ ./icons/
COPY js/ ./js/

# Guarda de build: garante que todos os arquivos essenciais do App Shell existem
RUN test -f /dist/index.html \
    && test -f /dist/manifest.json \
    && test -f /dist/sw.js \
    && test -f /dist/styles.css \
    && test -f /dist/js/app.js \
    && test -f /dist/js/db.js \
    && test -f /dist/js/oauth.js \
    && test -f /dist/js/api.js \
    && test -f /dist/js/mock_backend.js \
    && test -f /dist/icons/icon-192.svg \
    && test -f /dist/icons/icon-512.svg

# --- Estágio 2: servidor estático mínimo (zero Node.js) ---
FROM nginx:stable-alpine AS final

# Remove assets padrão do Nginx e aplica configuração dedicada para PWA
RUN rm -rf /usr/share/nginx/html/*
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=assets /dist/ /usr/share/nginx/html/

EXPOSE 80

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1/healthz >/dev/null 2>&1 || exit 1

CMD ["nginx", "-g", "daemon off;"]
