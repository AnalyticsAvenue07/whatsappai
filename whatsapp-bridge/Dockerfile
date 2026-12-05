FROM node:20-alpine

WORKDIR /app

# Install curl for healthcheck
RUN apk add --no-cache curl

# Copy package files first for layer caching
COPY package*.json ./
RUN npm install --omit=dev

# Copy application code (auth_info is excluded via .dockerignore)
COPY . .

# Ensure auth_info directory exists (volume will mount here)
RUN mkdir -p auth_info

# WhatsApp bridge runs on port 3001 (defined by PORT env var in .env)
EXPOSE 3001

CMD ["npm", "start"]
