import os
from pathlib import Path
BASE = Path(__file__).resolve().parent
BOT_TOKEN = os.getenv('BOT_TOKEN', '')  # токен между кавычками
OWNER_ID = int(os.getenv('OWNER_ID', '793655800'))
PARTNER_ID = int(os.getenv('PARTNER_ID', '5908293230'))
GROUP_ID = int(os.getenv('GROUP_ID', '0'))  # новый ID; 0 = сохранённый в базе
DB_PATH = Path(os.getenv('DB_PATH', '/app/data/family.db'))
PAGE_SIZE = 8
RANKS = {1:'Начальный',2:'Сокол',3:'Участник',4:'Опытный',5:'Ветеран',6:'Авторитет',7:'Старший',8:'Управляющий',9:'Старший управляющий',10:'Основатель',11:'Лидер'}
