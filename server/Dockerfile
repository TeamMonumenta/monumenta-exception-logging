FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY tracker/ tracker/
COPY cli/ cli/
COPY server.py bot.py ./

EXPOSE 8080 8081

CMD ["python", "server.py"]
