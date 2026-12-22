FROM node:22-slim
WORKDIR /app/gateway
COPY gateway/ ./
COPY frontend/ ../frontend/
USER node
CMD ["node", "server.js"]
