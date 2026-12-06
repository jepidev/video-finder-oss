FROM python:3.12-alpine
RUN apk add --no-cache findutils
WORKDIR /app
COPY helper.py ./
ENV PYTHONUNBUFFERED=1
EXPOSE 8790
CMD ["python", "/app/helper.py"]
