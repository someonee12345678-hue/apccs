FROM node:22-bookworm
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends python3 git \
    && npm install --global opencode-ai@1.19.6
