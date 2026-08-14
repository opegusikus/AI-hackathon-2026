FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# tsunagi.db and the customer-editable announcement clips are meant to
# outlive a container recreate — see docker-compose.yml's volumes. Everything
# else (code, default static/*.wav prompts) ships baked into the image.
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
