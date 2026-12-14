"""MediStock Flask inventory application. Demo storage is intentionally ephemeral."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging, os, re, uuid, secrets, hashlib, hmac
from functools import wraps

from flask import Flask, jsonify, render_template, request, session, redirect, url_for
try:
 from dotenv import load_dotenv
 load_dotenv()
except ImportError:
 pass
app = Flask(__name__)
secret_key=os.getenv('FLASK_SECRET_KEY')
if os.getenv('FLASK_ENV') == 'production' and not secret_key:
 raise RuntimeError('FLASK_SECRET_KEY must be set to a strong random value in production.')
app.config.update(SECRET_KEY=secret_key or 'dev-only-change-me', SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=os.getenv('FLASK_ENV') == 'production')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

DEMO = os.getenv('DEMO_MODE', 'true').lower() == 'true' or not os.getenv('AWS_REGION')
now = date.today()
medicines = [
 {'id':'m1','name':'Amoxicillin 500mg','generic':'Amoxicillin','category':'Antibiotics','batch':'AMX-24081','quantity':42,'unit':'capsules','threshold':50,'expiry':(now+timedelta(days=175)).isoformat(),'supplier':'NorthStar Pharma','location':'A-03-12','notes':'Store below 25°C','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m2','name':'Insulin Glargine','generic':'Insulin glargine','category':'Diabetes Care','batch':'INS-93821','quantity':18,'unit':'vials','threshold':20,'expiry':(now+timedelta(days=38)).isoformat(),'supplier':'Medline Distribution','location':'Cold-02','notes':'Refrigerated 2–8°C','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m3','name':'Paracetamol 500mg','generic':'Acetaminophen','category':'Pain Relief','batch':'PAR-15290','quantity':0,'unit':'tablets','threshold':100,'expiry':(now+timedelta(days=320)).isoformat(),'supplier':'NorthStar Pharma','location':'B-01-05','notes':'','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m4','name':'Salbutamol Inhaler','generic':'Albuterol','category':'Respiratory','batch':'SAL-48211','quantity':76,'unit':'inhalers','threshold':25,'expiry':(now+timedelta(days=66)).isoformat(),'supplier':'Apex Medical Supply','location':'C-02-08','notes':'','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m5','name':'Ceftriaxone 1g','generic':'Ceftriaxone','category':'Antibiotics','batch':'CEF-77201','quantity':128,'unit':'vials','threshold':30,'expiry':(now+timedelta(days=490)).isoformat(),'supplier':'Medline Distribution','location':'A-01-09','notes':'','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m6','name':'Atorvastatin 20mg','generic':'Atorvastatin','category':'Cardiovascular','batch':'ATO-11263','quantity':24,'unit':'tablets','threshold':40,'expiry':(now+timedelta(days=22)).isoformat(),'supplier':'Apex Medical Supply','location':'D-04-02','notes':'','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m7','name':'Lidocaine 2%','generic':'Lidocaine','category':'Anesthetics','batch':'LID-63670','quantity':89,'unit':'vials','threshold':20,'expiry':(now+timedelta(days=255)).isoformat(),'supplier':'NorthStar Pharma','location':'E-01-01','notes':'','created':datetime.now(timezone.utc).isoformat()},
 {'id':'m8','name':'Metformin 850mg','generic':'Metformin','category':'Diabetes Care','batch':'MET-35094','quantity':15,'unit':'tablets','threshold':60,'expiry':(now+timedelta(days=120)).isoformat(),'supplier':'Medline Distribution','location':'B-03-06','notes':'','created':datetime.now(timezone.utc).isoformat()},
]
activity=[]; movements=[]

def status(m):
 if int(m['quantity']) <= 0: return 'Out of Stock'
 if date.fromisoformat(m['expiry']) <= now + timedelta(days=int(os.getenv('EXPIRY_WARNING_DAYS','90'))): return 'Expiring Soon'
 if int(m['quantity']) <= int(m['threshold']): return 'Low Stock'
 return 'In Stock'
def log_event(m, action, delta=0, reason=''):
 event={'id':str(uuid.uuid4()),'medicine_id':m['id'],'medicine':m['name'],'action':action,'delta':delta,'reason':reason,'who':session.get('user','Alex Morgan'),'at':datetime.now(timezone.utc).isoformat()}
 activity.insert(0,event); movements.insert(0,event)
def auth(f):
 @wraps(f)
 def wrapper(*a,**kw):
  if not session.get('user'): return jsonify(error='Please sign in to continue.'),401
  if f.__name__ == 'delete_med' and session.get('role') != 'Administrator': return jsonify(error='Administrator access is required.'),403
  return f(*a,**kw)
 return wrapper
@app.before_request
def demo_auth():
 if request.method in ('POST','PUT','PATCH','DELETE'):
  if request.headers.get('X-CSRFToken') != session.get('_csrf'):
   return jsonify(error='Your session token expired. Reload the page and try again.'), 400

_ddb = None
_table = None
_users_table = None
def table():
 global _ddb, _table
 if _table is None:
  import boto3
  _ddb = boto3.resource('dynamodb', region_name=os.getenv('AWS_REGION'))
  _table = _ddb.Table(os.getenv('DYNAMODB_TABLE', 'medistock-medicines'))
 return _table
def users_table():
 global _ddb, _users_table
 if _users_table is None:
  import boto3
  if _ddb is None: _ddb = boto3.resource('dynamodb', region_name=os.getenv('AWS_REGION'))
  _users_table = _ddb.Table(os.getenv('DYNAMODB_USERS_TABLE', 'medistock-users'))
 return _users_table
def find_user(username):
 key=username.strip().lower()
 if DEMO: return demo_users.get(key)
 return users_table().get_item(Key={'username':key}).get('Item')
def records():
 if DEMO: return medicines
 try:
  items=table().scan().get('Items', [])
  for item in items:
   item['quantity']=int(item.get('quantity',0)); item['threshold']=int(item.get('threshold',0))
  return items
 except Exception:
  app.logger.exception('DynamoDB inventory read failed')
  raise
def save_record(m):
 low_now=int(m['quantity']) <= int(m['threshold'])
 was_alerted=bool(m.get('low_alert_active', False))
 m['low_alert_active']=low_now
 if low_now and not was_alerted and os.getenv('SNS_TOPIC_ARN') and not DEMO:
  try:
   import boto3
   boto3.client('sns',region_name=os.getenv('AWS_REGION')).publish(
    TopicArn=os.environ['SNS_TOPIC_ARN'],
    Subject='MediStock low stock alert',
    Message=f"{m['name']} (batch {m['batch']}) is at {m['quantity']} {m['unit']}; threshold is {m['threshold']}."
   )
  except Exception: app.logger.exception('SNS low-stock notification failed')
 if not DEMO: table().put_item(Item={k:(Decimal(str(v)) if k in ('quantity','threshold') else v) for k,v in m.items()})
def remove_record(m):
 if not DEMO: table().delete_item(Key={'id':m['id']})
@app.get('/')
def index():
 if not session.get('user'): return redirect(url_for('login'))
 cats=sorted({m['category'] for m in records()}); suppliers=sorted({m['supplier'] for m in records()})
 notifications=[{'text':f"{m['name']} is {status(m).lower()}",'id':m['id'],'read':False} for m in records() if status(m) in ('Low Stock','Out of Stock','Expiring Soon')]
 if not session.get('_csrf'): session['_csrf']=secrets.token_urlsafe(32)
 return render_template('index.html', demo=DEMO, user=session.get('user','Guest'), role=session.get('role','Staff'), cats=cats,suppliers=suppliers, warning=int(os.getenv('EXPIRY_WARNING_DAYS','90')), csrf_token=session['_csrf'])
@app.get('/api/medicines')
@auth
def list_meds():
 items=[{**m,'status':status(m)} for m in records()]
 return jsonify(items=items, demo=DEMO)
@app.post('/api/medicines')
@auth
def create_med():
 d=request.get_json(silent=True) or {}; err=validate(d)
 if err:return jsonify(error=err),400
 m={k:d.get(k,'') for k in ['name','generic','category','batch','unit','expiry','supplier','location','notes']}; m.update(id=str(uuid.uuid4()),quantity=int(d['quantity']),threshold=int(d['threshold']),created=datetime.now(timezone.utc).isoformat())
 records().insert(0,m) if DEMO else None; save_record(m); log_event(m,'Medicine added'); return jsonify(item={**m,'status':status(m)})
@app.put('/api/medicines/<mid>')
@auth
def update_med(mid):
 m=next((x for x in records() if x['id']==mid),None)
 if not m:return jsonify(error='Medicine not found.'),404
 d=request.get_json(silent=True) or {}; err=validate(d)
 if err:return jsonify(error=err),400
 for k in ['name','generic','category','batch','unit','expiry','supplier','location','notes']: m[k]=d.get(k,'')
 m['quantity']=int(d['quantity']);m['threshold']=int(d['threshold']);m['updated']=datetime.now(timezone.utc).isoformat();save_record(m);log_event(m,'Medicine details edited');return jsonify(item={**m,'status':status(m)})
@app.delete('/api/medicines/<mid>')
@auth
def delete_med(mid):
 m=next((x for x in records() if x['id']==mid),None)
 if not m:return jsonify(error='Medicine not found.'),404
 if DEMO: records().remove(m)
 remove_record(m); log_event(m,'Medicine deleted');return jsonify(ok=True)
@app.post('/api/medicines/<mid>/stock')
@auth
def stock_update(mid):
 m=next((x for x in records() if x['id']==mid),None); d=request.get_json(silent=True) or {}
 if not m:return jsonify(error='Medicine not found.'),404
 try: qty=int(d.get('quantity',0))
 except (TypeError,ValueError):return jsonify(error='Enter a whole number quantity.'),400
 kind=d.get('kind'); reason=str(d.get('reason','')).strip()
 if qty<=0:return jsonify(error='Quantity must be greater than zero.'),400
 if kind not in ('received','dispensed','adjusted'):return jsonify(error='Choose a valid update type.'),400
 delta=qty if kind in ('received','adjusted') else -qty
 if int(m['quantity'])+delta<0:return jsonify(error='This would reduce stock below zero.'),400
 m['quantity']=int(m['quantity'])+delta; save_record(m); log_event(m,kind.title(),delta,reason); return jsonify(item={**m,'status':status(m)})
@app.get('/api/activity')
@auth
def get_activity():return jsonify(items=activity[:40],movements=movements[:100])
@app.post('/api/session')
def sign_in():
 d=request.get_json(silent=True) or {}; name=str(d.get('name','')).strip(); password=str(d.get('password',''))
 configured=os.getenv('ADMIN_PASSWORD_HASH','')
 is_admin=bool(name == os.getenv('ADMIN_USERNAME','admin') and configured)
 user=find_user(name) if name and not is_admin else None
 stored_hash=user.get('password_hash') if user else (configured if is_admin else '')
 if not name or not password or not stored_hash:
  return jsonify(error='Invalid username or password.'),401
 try:
  algorithm,iterations,salt,expected=stored_hash.split('$',3)
  actual=hashlib.pbkdf2_hmac(algorithm,password.encode(),bytes.fromhex(salt),int(iterations)).hex()
 except Exception:
  app.logger.error('ADMIN_PASSWORD_HASH configuration is invalid'); return jsonify(error='Sign-in is not configured.'),503
 if not hmac.compare_digest(actual,expected): return jsonify(error='Invalid username or password.'),401
 session.clear(); session['user']=user.get('display_name',name) if user else name[:80]; session['username']=name.lower(); session['role']='Administrator' if is_admin else user.get('role','Staff'); session['_csrf']=secrets.token_urlsafe(32)
 return jsonify(ok=True,user=session['user'])

@app.get('/login')
def login():
 if session.get('user'): return redirect('/')
 if not session.get('_csrf'): session['_csrf']=secrets.token_urlsafe(32)
 return render_template('login.html',csrf=session['_csrf'])

demo_users={}
@app.get('/register')
def register():
 if not session.get('_csrf'): session['_csrf']=secrets.token_urlsafe(32)
 return render_template('register.html',csrf=session['_csrf'])

@app.post('/api/register')
def register_user():
 d=request.get_json(silent=True) or {}
 username=str(d.get('name','')).strip().lower(); display=str(d.get('display_name','')).strip(); password=str(d.get('password','')); confirm=str(d.get('confirm_password',''))
 if len(username)>254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",username): return jsonify(error='Enter a valid work email address.'),400
 if not display or len(display)>80: return jsonify(error='Enter your name (up to 80 characters).'),400
 if len(password)<12: return jsonify(error='Use a password with at least 12 characters.'),400
 if password!=confirm: return jsonify(error='The passwords do not match.'),400
 salt=secrets.token_bytes(16); digest=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,600000).hex()
 item={'username':username,'display_name':display,'password_hash':f"sha256$600000${salt.hex()}${digest}",'role':'Staff','created':datetime.now(timezone.utc).isoformat()}
 if DEMO:
  if username in demo_users:return jsonify(error='An account with that email already exists.'),409
  demo_users[username]=item
 else:
  try: users_table().put_item(Item=item,ConditionExpression='attribute_not_exists(username)')
  except Exception as exc:
   if exc.__class__.__name__=='ConditionalCheckFailedException': return jsonify(error='An account with that email already exists.'),409
   app.logger.exception('Account registration failed'); return jsonify(error='Registration is temporarily unavailable.'),503
 session.clear(); session['user']=display; session['username']=username; session['role']='Staff'; session['_csrf']=secrets.token_urlsafe(32)
 return jsonify(ok=True,user=display)
@app.post('/api/profile')
def update_profile():
 if not session.get('user'): return jsonify(error='Please sign in to continue.'),401
 d=request.get_json(silent=True) or {}; display=str(d.get('display_name','')).strip()
 if not display or len(display)>80: return jsonify(error='Enter a name up to 80 characters.'),400
 username=session.get('username','').lower(); user=find_user(username) if username else None
 try:
  if user:
   user['display_name']=display
   if DEMO: demo_users[username]=user
   else: users_table().update_item(Key={'username':username},UpdateExpression='SET display_name = :name',ExpressionAttributeValues={':name':display})
  session['user']=display
  return jsonify(ok=True,user=display)
 except Exception:
  app.logger.exception('Profile update failed'); return jsonify(error='Profile could not be updated.'),503

@app.post('/api/signout')
def sign_out():
 session.clear()
 return jsonify(ok=True)

def validate(d):
 required=['name','generic','category','batch','quantity','threshold','unit','expiry','supplier','location']
 if any(not str(d.get(k,'')).strip() for k in required):return 'Complete all required fields.'
 try:
  if int(d['quantity'])<0 or int(d['threshold'])<0:return 'Quantity and threshold cannot be negative.'
 except (ValueError,TypeError):return 'Quantity and threshold must be whole numbers.'
 try:date.fromisoformat(d['expiry'])
 except ValueError:return 'Enter a valid expiry date.'
 return None
@app.get('/health')
def health():return jsonify(status='ok',mode='demo' if DEMO else 'aws')
@app.errorhandler(404)
def not_found(e):return jsonify(error='The requested page was not found.'),404
@app.errorhandler(500)
def server_error(e):app.logger.exception('Unhandled application error');return render_template('error.html'),500
if __name__=='__main__':app.run(host='127.0.0.1',port=int(os.getenv('PORT','5000')),debug=os.getenv('FLASK_ENV')!='production')
