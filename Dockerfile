FROM apify/actor-python:3.12

COPY requirements.txt ./
RUN echo "Python version:" \
    && python3 --version \
    && echo "Pip version:" \
    && pip --version \
    && pip install --no-cache-dir -r requirements.txt

COPY .actor ./.actor
COPY src ./src

CMD ["python3", "-m", "src"]
