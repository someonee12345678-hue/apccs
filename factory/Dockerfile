# APCCS factory image: the exact place every APCCS job is built and tested.
# Python 3.11 (the oldest version APCCS supports) with git, pinned by digest so the
# image never changes under a job. Change the digest only in its own pull request.
FROM python@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN python3 -c "import sys; assert sys.version_info[:2] == (3, 11)" && git --version
