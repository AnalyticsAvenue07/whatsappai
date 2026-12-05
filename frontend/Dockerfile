# ─── Stage 1: Build the React application ──────────────────────────────────
FROM node:20-alpine AS build

WORKDIR /app

# Limit Node.js heap to 1024MB so npm run build does not OOM on t3.small
ENV NODE_OPTIONS=--max-old-space-size=1024

# Accept build-time API URLs (baked into the JS bundle at build time)
ARG REACT_APP_API_URL
ARG REACT_APP_WS_URL
ENV REACT_APP_API_URL=$REACT_APP_API_URL
ENV REACT_APP_WS_URL=$REACT_APP_WS_URL

# Copy package files first (cache dependencies layer)
COPY package*.json ./
# Use --legacy-peer-deps for react-scripts + React 18 compatibility
RUN npm install --legacy-peer-deps

COPY . .
RUN npm run build

# ─── Stage 2: Serve with Nginx ──────────────────────────────────────────────
FROM nginx:alpine

# Copy our custom nginx config (SPA routing + API proxy + WebSocket proxy)
COPY nginx.conf /etc/nginx/conf.d/default.conf

# Copy the built React bundle from the build stage
COPY --from=build /app/build /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
