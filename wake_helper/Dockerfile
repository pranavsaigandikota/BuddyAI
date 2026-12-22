FROM python:3.11-alpine
WORKDIR /app
COPY wol_helper.py /app/wol_helper.py
ENV WOL_HELPER_PORT=8766
CMD ["python", "/app/wol_helper.py"]
