FROM node:22-bookworm-slim
WORKDIR /srv
COPY package*.json ./
RUN npm ci --legacy-peer-deps --no-audit --no-fund
COPY . .
ENV API_URL=http://api:8000 NEXT_TELEMETRY_DISABLED=1 NODE_OPTIONS=--max-old-space-size=1250
RUN npm run build && chown -R node:node .next
ENV NODE_ENV=production
USER node
CMD ["npm","start"]
