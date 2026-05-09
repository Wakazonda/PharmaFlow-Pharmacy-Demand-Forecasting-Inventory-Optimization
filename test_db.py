import os
import sys
sys.path.append('src')
from dotenv import load_dotenv
load_dotenv()

from db_client import db

if not db:
    print("DB client is None!")
    sys.exit(1)

try:
    print("Testing batches...")
    res = db.table('batches').select('*').execute()
    print(f"Batches: {len(res.data)}")
    print("Testing products...")
    res2 = db.table('products').select('*').execute()
    print(f"Products: {len(res2.data)}")
except Exception as e:
    import traceback
    traceback.print_exc()
