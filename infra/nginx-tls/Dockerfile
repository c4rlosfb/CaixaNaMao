# Borda HTTPS do CaixaNaMão (issue #18) — nginx:alpine (~5-10 MB de RAM).
# O `openssl` só é necessário para gerar o certificado autoassinado na primeira
# subida (20-tls-cert.sh); em produção use os certificados montados em
# /etc/nginx/tls (ver docs/deploy-aws.md §7).
FROM nginx:alpine

RUN apk add --no-cache openssl

# O config é um template: o entrypoint oficial renderiza ${EDGE_HTTPS_PORT}
# em /etc/nginx/nginx.conf antes de subir (os $host/$remote_addr do nginx não
# são tocados, porque envsubst só substitui variáveis que existem no ambiente).
ENV NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx
ENV NGINX_ENVSUBST_TEMPLATE_SUFFIX=.template
ENV EDGE_HTTPS_PORT=443

COPY nginx.conf /etc/nginx/templates/nginx.conf.template
COPY proxy-params.conf /etc/nginx/snippets/proxy-params.conf
COPY proxy-params-sse.conf /etc/nginx/snippets/proxy-params-sse.conf
COPY 20-tls-cert.sh /docker-entrypoint.d/20-tls-cert.sh

RUN chmod +x /docker-entrypoint.d/20-tls-cert.sh

EXPOSE 80 443
