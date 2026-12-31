web: python manage.py migrate --no-input && gunicorn config.wsgi:application --threads 8 --timeout 60 --bind 0.0.0.0:$PORT
