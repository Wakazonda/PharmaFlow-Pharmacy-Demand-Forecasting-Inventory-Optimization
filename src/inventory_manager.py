import os
import sys
from datetime import datetime, timedelta

# Ensure src is in path to import db_client
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from db_client import db

class InventoryManager:
    def __init__(self, inventory_file=None, product_file=None):
        # We no longer need file paths, but keeping args for compatibility if needed
        if not db:
            raise ConnectionError("❌ Database connection failed.")
        
        print("✅ Inventory Manager Online (Database Backed).")

    def _get_product_by_search(self, search_term):
        """
        Helper: Search for a product by name (case-insensitive fuzzy match).
        Returns the first matching product dict or None.
        """
        try:
            # ilike is case-insensitive
            response = db.table("products").select("*").ilike("name", f"%{search_term}%").limit(1).execute()
            if response.data:
                return response.data[0]
            return None
        except Exception as e:
            print(f"⚠️ Search Error: {e}")
            return None

    def get_product_name(self, product_id):
        try:
            response = db.table("products").select("name").eq("id", product_id).single().execute()
            return response.data['name'] if response.data else "Unknown Product"
        except Exception:
            return "Unknown Product"

    # ==========================================
    # FEATURE 1: DASHBOARD
    # ==========================================
    def generate_risk_report(self, days_threshold=30):
        print(f"\n📢 --- GENERATING EXPIRY RISK REPORT (Threshold: {days_threshold} Days) ---")
        today = datetime.now().date()
        warning_date = today + timedelta(days=days_threshold)

        try:
            # Query batches that are expiring soon AND have stock
            response = db.table("batches")\
                .select("*, products(name)")\
                .lt("expiry_date", warning_date.isoformat())\
                .gt("quantity_remaining", 0)\
                .execute()
            
            risk_batches = response.data
            
            if not risk_batches:
                print("✅ Good News: No stock is expiring soon.")
                return []

            alerts = []
            for batch in risk_batches:
                prod_name = batch['products']['name'] if batch.get('products') else "Unknown"
                expiry = datetime.strptime(batch['expiry_date'], "%Y-%m-%d").date()
                days_left = (expiry - today).days
                
                message = (f"⚠️ ALERT: {prod_name} (Batch {batch['internal_batch_code']}) "
                           f"expires in {days_left} days! Qty: {batch['quantity_remaining']}")
                alerts.append(message)
                print(message)
            return alerts
            
        except Exception as e:
            print(f"❌ Risk Report Error: {e}")
            return []

    # ==========================================
    # FEATURE 2: FEFO LOGIC
    # ==========================================
    def get_batch_to_sell(self, user_input_name, qty_needed):
        """
        Input: "Dolo" or "dolo 650"
        Logic: Finds the closest product match, then picks the oldest batch from DB.
        """
        # --- A. SMART SEARCH ---
        product = self._get_product_by_search(user_input_name)
        
        if not product:
            return f"❌ ERROR: Product '{user_input_name}' not found in catalog."

        p_id = product['id']
        real_product_name = product['name']
        is_prescription = product['requires_prescription']

        # --- B. INVENTORY LOOKUP & C. FEFO SORTING ---
        try:
            today = datetime.now().date()

            # Get non-expired matching batches with stock > 0, ordered by expiry_date ASC
            response = db.table("batches")\
                .select("*")\
                .eq("product_id", p_id)\
                .gt("quantity_remaining", 0)\
                .gte("expiry_date", today.isoformat())\
                .order("expiry_date", desc=False)\
                .execute()
            
            my_batches = [
                b for b in (response.data or [])
                if b.get("quantity_remaining", 0) > 0
                and datetime.strptime(b["expiry_date"][:10], "%Y-%m-%d").date() >= today
            ]
            my_batches.sort(key=lambda b: b["expiry_date"])
            
            if not my_batches:
                return f"❌ OUT OF STOCK: We have no non-expired batches of '{real_product_name}'."

            # Check Total Quantity across non-expired batches
            total_stock = sum(b['quantity_remaining'] for b in my_batches)
            if total_stock < qty_needed:
                 return f"❌ INSUFFICIENT STOCK: Requested {qty_needed}, but only {total_stock} non-expired units available."

            # Allocate across batches in FEFO order
            remaining_needed = qty_needed
            allocations = []
            for batch in my_batches:
                if remaining_needed <= 0:
                    break
                take_qty = min(remaining_needed, batch['quantity_remaining'])
                exp_date = datetime.strptime(batch['expiry_date'][:10], "%Y-%m-%d").date()
                allocations.append({
                    "batch_code": batch['internal_batch_code'],
                    "batch_uuid": batch['id'],
                    "qty": take_qty,
                    "days_until_expiry": (exp_date - today).days,
                })
                remaining_needed -= take_qty

            # Best batch is the first one (closest non-expired expiry) due to sorting
            best_batch = my_batches[0]
            days_until = allocations[0]["days_until_expiry"]

            recommendation = {
                "Product": real_product_name,
                "Sell_From_Batch": best_batch['internal_batch_code'],
                "Batch_UUID": best_batch['id'], # Need UUID for transaction
                "Days_Until_Expiry": days_until,
                "Compliance_Check": "🔴 VERIFY PRESCRIPTION" if is_prescription else "🟢 OTC - Safe to Sell",
                "Batch_Allocations": allocations,
            }

            return recommendation

        except Exception as e:
            return f"❌ DB Error: {e}"

    def get_total_stock(self, product_name):
        """
        Returns total available quantity for a given product name.
        """
        product = self._get_product_by_search(product_name)
        if not product:
            return 0
            
        try:
            today = datetime.now().date()
            # Sum quantity_remaining for non-expired batches of this product
            response = db.table("batches")\
                .select("quantity_remaining, expiry_date")\
                .eq("product_id", product['id'])\
                .gt("quantity_remaining", 0)\
                .gte("expiry_date", today.isoformat())\
                .execute()
            total = sum(
                item['quantity_remaining']
                for item in (response.data or [])
                if not item.get('expiry_date')
                or datetime.strptime(item['expiry_date'][:10], "%Y-%m-%d").date() >= today
            )
            return int(total)
        except Exception as e:
            print(f"Error getting stock: {e}")
            return 0
            
    # Helper to expose products dataframe-like structure for the dashboard if needed
    # (The dashboard currently accesses .products_df directly in some places)
    # We should probably mock this property or refactor dashboard.
    # For now, let's allow dashboard to break and we fix dashboard later?
    # Or provide a property that fetches all products.
    @property
    def products_df(self):
        # Compatibility layer: Return all products as a pandas DF
        # dashboard.py uses: inventory_engine.products_df['name'].tolist()
        try:
            import pandas as pd
            res = db.table("products").select("*").execute()
            df = pd.DataFrame(res.data)
            if df.empty:
                return pd.DataFrame(columns=["id", "name", "category", "base_price", "requires_prescription"])
            return df
        except Exception:
            import pandas as pd
            return pd.DataFrame(columns=["id", "name", "category", "base_price", "requires_prescription"]) # Empty

    def check_batch_exists(self, internal_batch_code):
        """
        Checks if a batch exists directly in the database without pagination limits.
        """
        try:
            res = db.table("batches").select("id").eq("internal_batch_code", internal_batch_code).limit(1).execute()
            return len(res.data) > 0
        except Exception:
            return False

    @property
    def inventory_df(self):
        # Compatibility layer: Return all batches
        # dashboard.py uses: inventory_engine.inventory_df
        try:
            import pandas as pd
            res = db.table("batches").select("*").limit(10000).execute()
            df = pd.DataFrame(res.data)
            # Rename columns to match old CSV format if needed by dashboard
            # Old: Batch_ID, Product_ID, Qty, Expiry_Date, Mfg_Date
            # New: internal_batch_code, product_id, quantity_remaining, expiry_date, manufacture_date
            if df.empty:
                return pd.DataFrame(columns=["Batch_ID", "Product_ID", "Qty", "Expiry_Date", "Mfg_Date"])

            df = df.rename(columns={
                "internal_batch_code": "Batch_ID",
                "product_id": "Product_ID",
                "quantity_remaining": "Qty",
                "expiry_date": "Expiry_Date",
                "manufacture_date": "Mfg_Date"
            })
            df['Expiry_Date'] = pd.to_datetime(df['Expiry_Date'])
            return df
        except Exception:
            import pandas as pd
            return pd.DataFrame(columns=["Batch_ID", "Product_ID", "Qty", "Expiry_Date", "Mfg_Date"])

    def add_batch(self, product_name, supplier_batch, expiry_date, quantity, mfg_date):
        """
        Adds a new batch to inventory.
        Auto-generates internal_batch_code: PRODUCT-YYYYMM-XXX
        """
        try:
            if not supplier_batch or not str(supplier_batch).strip():
                return "❌ Error: Supplier batch number is required."

            qty_int = int(quantity)
            if qty_int <= 0:
                return "❌ Error: Quantity must be greater than 0."

            exp_dt = datetime.strptime(str(expiry_date)[:10], "%Y-%m-%d").date()
            mfg_dt = datetime.strptime(str(mfg_date)[:10], "%Y-%m-%d").date()
            if exp_dt <= mfg_dt:
                return "❌ Error: Expiry date must be after manufacturing date."

            # 1. Get Product ID
            product = self._get_product_by_search(product_name)
            if not product:
                return f"❌ Error: Product '{product_name}' not found."
            
            p_id = product['id']
            p_name_short = product['name'].split()[0].upper()[:4] # First 4 chars of name
            
            # 2. Generate Internal Batch Code
            # Format: CODE-YYYYMM-SEQUENCENO
            # Sanitize product name: Remove non-alphanumeric, take first 5 uppercase
            clean_name = ''.join(c for c in product['name'] if c.isalnum()).upper()
            p_code = clean_name[:5]
            
            now_str = datetime.now().strftime("%Y%m")
            base_code = f"{p_code}-{now_str}"
            
            # Find existing batches with this prefix to determine next sequence
            # Query all matching codes to find max sequence
            response = db.table("batches").select("internal_batch_code").ilike("internal_batch_code", f"{base_code}%").execute()
            
            max_seq = 0
            for record in response.data:
                code = record.get('internal_batch_code', '')
                if code.startswith(base_code):
                    try:
                        # Extract "001" from "DOLO-202402-001"
                        parts = code.split('-')
                        if len(parts) >= 3:
                            seq_part = parts[-1]
                            if seq_part.isdigit():
                                seq = int(seq_part)
                                if seq > max_seq:
                                    max_seq = seq
                    except Exception:
                        pass
            
            next_seq = max_seq + 1
            internal_code = f"{base_code}-{str(next_seq).zfill(3)}"
            
            # 3. Insert
            data = {
                "product_id": p_id,
                "supplier_batch_number": supplier_batch,
                "internal_batch_code": internal_code,
                "quantity_remaining": int(quantity),
                "expiry_date": expiry_date, # YYYY-MM-DD
                "manufacture_date": mfg_date
            }
            
            db.table("batches").insert(data).execute()
            return f"✅ Batch Added! New Code: {internal_code}"
        except Exception as e:
            return f"❌ Error adding batch: {e}"

    def delete_batch(self, internal_batch_code):
        """
        Deletes a batch from the database based on its internal_batch_code.
        If it has transactions linked to it, we'll try to just set its stock to 0 and archive it, 
        or let the database throw an error depending on constraints.
        """
        try:
            # First check if the batch exists
            batch_res = db.table("batches").select("id").eq("internal_batch_code", internal_batch_code).execute()
            if not batch_res.data:
                return f"❌ Batch '{internal_batch_code}' not found."
                
            batch_uuid = batch_res.data[0]['id']
            
            # Check if there are transactions. If there are, delete might fail due to FK.
            txn_res = db.table("transactions").select("id", count="exact").eq("batch_id", batch_uuid).execute()
            if txn_res.count > 0:
                # Better to set stock to 0 to keep transaction history intact
                db.table("batches").update({"quantity_remaining": 0}).eq("id", batch_uuid).execute()
                return f"⚠️ Batch '{internal_batch_code}' has sales history. Stock set to 0 (Archived) instead of full deletion."
            
            # Safe to delete
            db.table("batches").delete().eq("id", batch_uuid).execute()
            return f"✅ Batch '{internal_batch_code}' successfully deleted."
        except Exception as e:
            return f"❌ Error deleting batch: {e}"

if __name__ == "__main__":
    im = InventoryManager() 
    print("Testing Search for 'dolo'...")
    print(im.get_batch_to_sell("dolo", 2))