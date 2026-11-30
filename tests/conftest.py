"""Configuración común de tests: las variables que config.py exige
para importar (SECRET_KEY y MONGODB_URL) se ponen aquí antes de
que se importe ningún módulo del backend. Los tests usan Mongo
en memoria (mongomock-motor), nunca Atlas.
"""
import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci0123456789")
os.environ.setdefault("MONGODB_URL", "mongodb://localhost:27017/candleclash-test")
