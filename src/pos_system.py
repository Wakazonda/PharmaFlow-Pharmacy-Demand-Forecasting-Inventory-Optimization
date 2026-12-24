import os
import sys
from datetime import datetime

# Ensure src is in path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from db_client import db

class POS_System:
    def __init__(self, transactions_file=None, inventory_file=None):
        if not db:
            raise ConnectionError("❌ Database connection failed.")
        print("✅ POS System Online (Database Backed).")

    # ==========================================
    # FEATURE 1: RECORD A NEW SALE
    # ==========================================
    def _get_unit_price(self, product_id):
        """
        Resolves the unit price for a product from the products table,
        falling back to the latest priced transaction or catalog defaults.
        """
        prod_name = None
        try:
            prod_res = db.table("products").select("*").eq("id", product_id).limit(1).execute()
            if prod_res.data:
                prod = prod_res.data[0]
                prod_name = prod.get("name")
                for col in ("base_price", "price", "unit_price"):
                    val = prod.get(col)
                    if val is not None and float(val) > 0:
                        return float(val)
        except Exception:
            pass

        try:
            txn_res = (
                db.table("transactions")
                .select("unit_price")
                .eq("product_id", product_id)
                .gt("unit_price", 0)
                .order("transaction_date", desc=True)
                .limit(1)
                .execute()
            )
            if txn_res.data:
                val = txn_res.data[0].get("unit_price")
                if val is not None and float(val) > 0:
                    return float(val)
        except Exception:
            pass

        if prod_name:
            try:
                from generate_fake_data import DatasetGenerator
                for item in DatasetGenerator.CATALOG:
                    if item["name"].lower() == prod_name.lower():
                        return float(item["price"])
            except Exception:
                pass

        return 0.0

    def process_sale(self, customer_phone, product_id, batch_id, qty):
        """
        Records a sale in DB and updates inventory.
        Returns (success: bool, message: str).
        """
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            msg = f"Invalid quantity: {qty}. Must be a positive integer."
            print(f"❌ Error: {msg}")
            return False, msg

        if not batch_id or not str(batch_id).strip():
            msg = "Batch ID is required."
            print(f"❌ Error: {msg}")
            return False, msg

        try:
            # Try to find batch by internal code (use limit(1) to avoid PGRST116 if duplicates exist)
            batch_res = db.table("batches").select("id, product_id, quantity_remaining, expiry_date").eq("internal_batch_code", batch_id).limit(1).execute()
            if not batch_res.data:
                msg = f"Batch {batch_id} not found."
                print(f"❌ Error: {msg}")
                return False, msg

            batch_data = batch_res.data[0]
            batch_uuid = batch_data['id']
            real_product_id = batch_data['product_id'] # Use the real product ID from batch
            current_qty = batch_data['quantity_remaining']

            expiry_str = batch_data.get('expiry_date')
            if expiry_str:
                exp_date = datetime.strptime(expiry_str[:10], "%Y-%m-%d").date()
                if exp_date < datetime.now().date():
                    msg = f"Batch {batch_id} has expired ({expiry_str[:10]})."
                    print(f"❌ Error: {msg}")
                    return False, msg

            if current_qty < qty:
                msg = f"Not enough stock in batch {batch_id}. Has {current_qty}, trying to sell {qty}."
                print(f"❌ Error: {msg}")
                return False, msg

            unit_price = self._get_unit_price(real_product_id)
            total_amount = round(unit_price * qty, 2)

            # 2. Update Inventory first with optimistic concurrency guard
            new_qty = current_qty - qty
            update_res = (
                db.table("batches")
                .update({"quantity_remaining": new_qty})
                .eq("id", batch_uuid)
                .eq("quantity_remaining", current_qty)
                .execute()
            )
            if not update_res.data:
                msg = f"Stock for batch {batch_id} changed concurrently. Please retry."
                print(f"❌ Error: {msg}")
                return False, msg

            # 3. Insert Transaction (rollback inventory update if insert fails)
            txn_data = {
                "product_id": real_product_id,
                "batch_id": batch_uuid,
                "quantity": qty,
                "transaction_type": "SALE",
                "customer_phone": customer_phone,
                "transaction_date": datetime.now().isoformat(),
                "unit_price": unit_price,
                "total_amount": total_amount,
            }
            try:
                db.table("transactions").insert(txn_data).execute()
            except Exception as insert_err:
                db.table("batches").update({"quantity_remaining": current_qty}).eq("id", batch_uuid).execute()
                raise insert_err

            msg = f"Sold {qty} of Batch {batch_id} to {customer_phone} (₹{total_amount:,.2f})"
            print(f"💰 SALE COMPLETE: {msg}")
            return True, msg

        except Exception as e:
            msg = f"Transaction Failed: {e}"
            print(f"❌ {msg}")
            return False, msg

    def process_multi_batch_sale(self, customer_phone, allocations):
        """
        Validates and records a sale split across multiple FEFO batches.
        Returns (success: bool, message: str).
        """
        if not allocations:
            return False, "No batch allocations provided."

        today = datetime.now().date()
        # Pre-validate all batches before mutating any inventory
        for alloc in allocations:
            batch_code = alloc["batch_code"]
            req_qty = alloc["qty"]
            try:
                batch_res = (
                    db.table("batches")
                    .select("id, quantity_remaining, expiry_date")
                    .eq("internal_batch_code", batch_code)
                    .limit(1)
                    .execute()
                )
            except Exception as e:
                return False, f"Failed to verify batch {batch_code}: {e}"

            if not batch_res.data:
                return False, f"Batch {batch_code} not found."

            b = batch_res.data[0]
            exp_str = b.get("expiry_date")
            if exp_str and datetime.strptime(exp_str[:10], "%Y-%m-%d").date() < today:
                return False, f"Batch {batch_code} has expired ({exp_str[:10]})."
            if b["quantity_remaining"] < req_qty:
                return False, f"Not enough stock in batch {batch_code}. Has {b['quantity_remaining']}, requested {req_qty}."

        completed = []
        for alloc in allocations:
            ok, msg = self.process_sale(
                customer_phone=customer_phone,
                product_id=None,
                batch_id=alloc["batch_code"],
                qty=alloc["qty"],
            )
            if not ok:
                return False, msg
            completed.append(f"{alloc['batch_code']} (x{alloc['qty']})")

        return True, f"Sold across {len(completed)} batch(es): {', '.join(completed)}"

    # ==========================================
    # FEATURE 2: CUSTOMER SAFETY REMINDERS
    # ==========================================
    def send_expiry_reminders(self, batch_code_checking):
        print(f"\n📨 --- CHECKING CUSTOMERS FOR BATCH: {batch_code_checking} ---")

        try:
            # 1. Get Batch Info
            batch_res = db.table("batches").select("id, expiry_date").eq("internal_batch_code", batch_code_checking).limit(1).execute()
            if not batch_res.data:
                print("❌ Error: Batch not found.")
                return

            batch_uuid = batch_res.data[0]['id']
            expiry_date = batch_res.data[0]['expiry_date']

            # 2. Find Customers
            # Select distinct customer_phone from transactions where batch_id = uuid
            response = db.table("transactions").select("customer_phone").eq("batch_id", batch_uuid).execute()
            
            customers = set(r['customer_phone'] for r in response.data if r.get('customer_phone'))

            if not customers:
                print("✅ No customers bought this specific batch.")
                return

            print(f"⚠️ Found {len(customers)} customers who possess this batch.")

            # 3. Simulate Send
            for phone in customers:
                msg = (
                    f"📲 [SMS SENT] To {phone}: "
                    f"'Hello! Safety Reminder from PharmaTrack. "
                    f"The medicine you purchased (Batch {batch_code_checking}) "
                    f"will expire on {expiry_date}. Please check your cabinet!'"
                )
                print(msg)

        except Exception as e:
            print(f"❌ Error sending reminders: {e}")

    def get_total_transaction_count(self):
        """
        Returns the true total count of transactions in the DB.
        """
        try:
            # count='exact', head=True -> performs a count query without fetching data
            res = db.table("transactions").select("*", count="exact", head=True).execute()
            return res.count
        except Exception:
            return 0

    def get_transactions_by_batch(self, batch_code):
        """
        Returns all transactions for a specific batch code as a pandas DataFrame.
        """
        import pandas as pd
        try:
            # 1. Get batch UUIDs (in case of duplicates)
            batch_res = db.table("batches").select("id").eq("internal_batch_code", batch_code).execute()
            if not batch_res.data:
                return pd.DataFrame(columns=[
                    "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                    "Customer_Phone", "Price_At_Sale", "Total_Amount"
                ])
                
            batch_uuids = [b['id'] for b in batch_res.data]
            
            # 2. Fetch all transactions for these batch_uuids
            res = db.table("transactions")\
                .select("*, products(name)")\
                .in_("batch_id", batch_uuids)\
                .order("transaction_date", desc=True)\
                .execute()
                
            data = []
            for r in res.data:
                prod_name = r['products']['name'] if r.get('products') else "Unknown"
                
                data.append({
                    "Transaction_ID": r['id'],
                    "Date": r['transaction_date'],
                    "Product": prod_name,
                    "Batch": batch_code,
                    "Qty_Sold": r['quantity'],
                    "Customer_Phone": r['customer_phone'],
                    "Price_At_Sale": r['unit_price'],
                    "Total_Amount": r['total_amount']
                })

            df = pd.DataFrame(data)
            if df.empty:
                return pd.DataFrame(columns=[
                    "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                    "Customer_Phone", "Price_At_Sale", "Total_Amount"
                ])
            return df
        except Exception as e:
            print(f"Error fetching transactions for batch {batch_code}: {e}")
            return pd.DataFrame(columns=[
                "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                "Customer_Phone", "Price_At_Sale", "Total_Amount"
            ])

    # Compatibility Property
    @property
    def transactions_df(self):
        try:
            import pandas as pd
            # Fetch recent transactions with JOINS to get names
            # transactions -> products (name)
            # transactions -> batches (internal_batch_code)
            res = db.table("transactions")\
                .select("*, products(name), batches(internal_batch_code)")\
                .order("transaction_date", desc=True)\
                .limit(200)\
                .execute()
            
            data = []
            for r in res.data:
                # Handle flattened structure
                prod_name = r['products']['name'] if r.get('products') else "Unknown"
                batch_code = r['batches']['internal_batch_code'] if r.get('batches') else "None"
                
                data.append({
                    "Transaction_ID": r['id'],
                    "Date": r['transaction_date'],
                    "Product": prod_name,
                    "Batch": batch_code,
                    "Qty_Sold": r['quantity'],
                    "Customer_Phone": r['customer_phone'],
                    "Price_At_Sale": r['unit_price'],
                    "Total_Amount": r['total_amount']
                })

            df = pd.DataFrame(data)
            if df.empty:
                return pd.DataFrame(columns=[
                    "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                    "Customer_Phone", "Price_At_Sale", "Total_Amount"
                ])
            return df
        except Exception as e:
             import pandas as pd
             print(f"Error fetching transactions_df: {e}")
             return pd.DataFrame(columns=[
                "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                "Customer_Phone", "Price_At_Sale", "Total_Amount"
            ])

    def get_filtered_transactions(self, days=None):
        """
        Returns transactions filtered by the last `days` days. 
        If days is None, returns top 10000 transactions (effectively all recent ones).
        """
        try:
            import pandas as pd
            from datetime import datetime, timedelta
            
            query = db.table("transactions").select("*, products(name), batches(internal_batch_code)")
            
            if days is not None:
                cutoff_date = (datetime.now() - timedelta(days=days)).isoformat()
                query = query.gte("transaction_date", cutoff_date)
                
            res = query.order("transaction_date", desc=True).limit(10000).execute()
            
            data = []
            for r in res.data:
                prod_name = r['products']['name'] if r.get('products') else "Unknown"
                batch_code = r['batches']['internal_batch_code'] if r.get('batches') else "None"
                
                data.append({
                    "Transaction_ID": r['id'],
                    "Date": r['transaction_date'],
                    "Product": prod_name,
                    "Batch": batch_code,
                    "Qty_Sold": r['quantity'],
                    "Customer_Phone": r['customer_phone'],
                    "Price_At_Sale": r['unit_price'],
                    "Total_Amount": r['total_amount']
                })

            df = pd.DataFrame(data)
            if df.empty:
                return pd.DataFrame(columns=[
                    "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                    "Customer_Phone", "Price_At_Sale", "Total_Amount"
                ])
            return df
        except Exception as e:
            print(f"Error fetching filtered transactions: {e}")
            import pandas as pd
            return pd.DataFrame(columns=[
                "Transaction_ID", "Date", "Product", "Batch", "Qty_Sold",
                "Customer_Phone", "Price_At_Sale", "Total_Amount"
            ])

if __name__ == "__main__":
    pos = POS_System()