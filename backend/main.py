from pathlib import Path
import math
from decimal import Decimal, ROUND_HALF_UP
import hashlib, hmac, secrets, json, re
from datetime import datetime, timedelta, timezone
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi import FastAPI,File,Form,HTTPException,UploadFile,Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from db import get_conn,init_db
from parser import PDFParseError,extract_text_from_pdf,extract_text_from_image,inspect_estimate_text
from planner import build_plan
from pdf_export import build_renovation_pdf
from consumption import estimate as estimate_consumption
from schemas import EstimateRequest,MaterialCalculationRequest
from room_geometry import room_geometry
app=FastAPI(title="Smart Renovation API",version="2.4.0",description="Планирование полного или частичного ремонта, список покупок и проверка сметы.")
import os
app.add_middleware(CORSMiddleware,allow_origins=["http://localhost:5173","http://127.0.0.1:5173",os.getenv("FRONTEND_URL","").rstrip("/")],allow_credentials=True,allow_methods=["GET","POST","PUT","DELETE","OPTIONS"],allow_headers=["*"])

@app.exception_handler(HTTPException)
async def http_error_handler(request: Request, exc: HTTPException):
    message = exc.detail if isinstance(exc.detail, str) else "Запрос не может быть обработан"
    details = exc.detail if not isinstance(exc.detail, str) else None
    return JSONResponse(status_code=exc.status_code, content={"error": {"code": "http_error", "message": message, "details": details}})

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content=jsonable_encoder({"error": {"code": "validation_error", "message": "Проверьте введённые данные", "details": exc.errors()}}))

init_db()
MAX_PDF_BYTES=10*1024*1024
@app.get("/", response_model=dict)
def root(): return {"name":"Smart Renovation API","version":app.version,"docs":"/docs","health":"/health","ai_segmentation":"/visualize/sam2-segment","analytics":"/analytics/catalog-quality"}
@app.get("/health", response_model=dict)
def health():
    with get_conn() as c: c.execute("SELECT 1").fetchone()
    return {"status":"ok","database":"sqlite","api_version":app.version}
@app.get("/rooms", response_model=list[dict])
def rooms(): return [{"code":k,"name":v} for k,v in [("living_room","Гостиная"),("bedroom","Спальня"),("kitchen","Кухня"),("bathroom","Ванная"),("hallway","Коридор"),("other","Другое")]]
@app.get("/surfaces", response_model=list[dict])
def surfaces(): return [{"code":"wall","name":"Стена","unit":"м²"},{"code":"floor","name":"Пол","unit":"м²"},{"code":"ceiling","name":"Потолок","unit":"м²"}]
@app.get("/sections", response_model=list[dict])
def sections():
    with get_conn() as c: rows=c.execute("SELECT code,name FROM sections ORDER BY rowid").fetchall()
    return [dict(r) for r in rows]
@app.get("/rooms/geometry", response_model=dict)
def rooms_geometry(length_m:float,width_m:float,height_m:float=2.7,doors:int=1,windows:int=1):
    """Площадь пола/потолка/стен и периметр по размерам комнаты — вместо ввода площади на глаз."""
    try: return room_geometry(length_m,width_m,height_m,doors,windows)
    except ValueError as exc: raise HTTPException(422,str(exc))
@app.get("/materials", response_model=list[dict])
def materials(surface:str|None=None,category:str|None=None,include_unverified:bool=False):
    # По умолчанию показываем только демонстрационные и проверенные записи.
    # Старый импортированный каталог доступен лишь по явному запросу.
    q="SELECT id,name,category,compatible_surface,unit,price_kgs,coverage_per_unit,waste_percent,quantity_basis,pack_size,coats,source,price_date,is_placeholder FROM materials WHERE 1=1"; p=[]
    if not include_unverified:
        q += " AND (source IS NULL OR source != 'legacy catalog; unverified')"
    if surface:
        if surface not in ("wall","floor","ceiling"): raise HTTPException(422,"surface должен быть wall, floor или ceiling")
        q+=" AND (compatible_surface IS NULL OR compatible_surface=?)"; p.append(surface)
    if category: q+=" AND category=?"; p.append(category)
    q+=" ORDER BY category,name"
    with get_conn() as c: rows=c.execute(q,p).fetchall()
    return [{**dict(r),"is_placeholder":bool(r["is_placeholder"])} for r in rows]
DISCRETE_UNITS=("мешок","упаковка","рулон","шт.","штука","ведро 10 кг")  # продаются только целыми штуками

def _is_discrete_unit(unit):
    """Recognize package labels with qualifiers, e.g. 'упаковка 250 шт.'."""
    value=(unit or "").strip().lower()
    return any(value == item or value.startswith(item + " ") for item in DISCRETE_UNITS)
def _ceil(x): return math.ceil(round(x,9))  # round защищает от ошибок float: 4.0000000001 -> 4
def calc(c,mid,area,waste=None,perimeter=None,surface=None,condition=None):
    """Product-aware calculation. Thickness defaults are selected by the engine, not requested from the user."""
    r=c.execute("SELECT * FROM materials WHERE id=?",(mid,)).fetchone()
    if r is None: raise HTTPException(404,f"Материал с id={mid} не найден")
    if r["source"] == "legacy catalog; unverified":
        raise HTTPException(409,"Этот материал из старого каталога не проверен и не может использоваться в расчёте.")
    if surface and r["compatible_surface"] and r["compatible_surface"]!=surface:
        raise HTTPException(422,f"Материал «{r['name']}» предназначен для поверхности «{r['compatible_surface']}», а не «{surface}».")
    w=waste if waste is not None else (r["waste_percent"] or 0)
    basis=r["quantity_basis"] or "area"
    base=perimeter if basis=="perimeter" else area
    pack=r["pack_size"] or (1 if _is_discrete_unit(r["unit"]) else None)
    coats = int(r["coats"] or 1)
    item={"material_id":r["id"],"name":r["name"],"unit":r["unit"],"status":"ok","quantity_basis":basis,"basis_value":base,
          "needed_quantity":None,"pack_size":pack,"packs_to_buy":None,"purchase_quantity":None,"waste_percent":w,"coats":coats,
          "coverage_per_unit":r["coverage_per_unit"],"price_per_unit_kgs":r["price_kgs"],"estimated_total_kgs":None,"is_placeholder":bool(r["is_placeholder"]),"required_base_quantity":None,"required_base_unit":None,
          "source":r["source"],"source_url":source_url(r["source"]),"price_date":r["price_date"],"note":None,"calculation_method":"catalogue_coverage","assumptions":[]}
    if base is None:
        item.update(status="needs_input",note="Для расчёта нужен периметр комнаты: укажите размеры помещения. Количество не рассчитано, чтобы не выдавать неверное число.")
        return item
    profile=estimate_consumption(r["name"], area, condition, coats) if basis=="area" else None
    if profile:
        needed_base=float(profile["required_base"])*(1+w/100)
        item["calculation_method"]=profile["method"]
        item["assumptions"]=profile.get("assumptions",[])
        item["consumption_source_note"]=profile.get("source_note")
        item["consumption_source_url"]=profile.get("source_url")
        for key in ("thickness_mm","consumption_kg_m2"):
            if key in profile: item[key]=profile[key]
        item["coats"]=profile.get("coats",coats)
        item["required_base_quantity"]=round(needed_base,2)
        item["required_base_unit"]=profile.get("base_unit")
        if profile["method"] in ("plaster","adhesive","putty","primer","paint","grout"):
            pack_content=float(profile["pack_kg"])
            packs=_ceil(needed_base/pack_content)
            if profile["method"]=="grout":
                # Продаётся упаковками 2 кг; цена в каталоге — за кг, поэтому покупаем целое число упаковок в кг.
                item.update(needed_quantity=round(needed_base,2),purchase_quantity=round(packs*pack_content,2),packs_to_buy=packs,pack_size=pack_content)
                item["note"]=f"Затирка продаётся упаковками по {pack_content:g} кг: нужно {packs} уп."
            else:
                item.update(needed_quantity=round(needed_base,2),purchase_quantity=packs,packs_to_buy=packs,pack_size=pack_content,unit="мешок" if "Штукатурка" in r["name"] or "Клей" in r["name"] or "Шпакл" in r["name"] else "ведро 10 кг")
        else:
            item.update(needed_quantity=round(needed_base,3),purchase_quantity=round(needed_base,3))
    else:
        if not r["coverage_per_unit"] or r["coverage_per_unit"]<=0:
            item.update(status="no_consumption_data",note="Для этого товара нет подтверждённой нормы расхода."); return item
        needed=base/r["coverage_per_unit"]*coats*(1+w/100)
        if pack:
            packs=_ceil(needed/pack); purchase=round(packs*pack,2); item["packs_to_buy"]=packs
        else:
            purchase=math.ceil(round(needed*100,6))/100
        item.update(needed_quantity=round(needed,2),purchase_quantity=purchase)
    if r["price_kgs"] is None: item.update(status="no_price",note="Для материала не задана цена.")
    else: item["estimated_total_kgs"]=float((Decimal(str(item["purchase_quantity"])) * Decimal(str(r["price_kgs"]))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if basis=="perimeter":
        pieces=_ceil(item["needed_quantity"]/2.5) if item["needed_quantity"] else None
        item["note"]="Дверные проёмы автоматически не вычитаются; добавлен запас 5%."+(f" Ориентир: примерно {pieces} планок по 2,5 м (длину планки уточните у продавца)." if pieces else "")
    return item

@app.post("/materials/calculate", response_model=dict)
def calculate(req:MaterialCalculationRequest):
    with get_conn() as c: return calc(c,req.material_id,req.area_m2,req.waste_percent,req.perimeter_m,req.surface)

@app.get("/materials/recommendations", response_model=dict)
def material_recommendations(material_id:int):
    with get_conn() as c:
        parent=c.execute("SELECT id,name FROM materials WHERE id=?",(material_id,)).fetchone()
        if parent is None: raise HTTPException(404,"Материал не найден")
        checked=c.execute("SELECT source FROM materials WHERE id=?",(material_id,)).fetchone()
        if checked and checked["source"] == "legacy catalog; unverified":
            raise HTTPException(409,"Материал из старого непроверенного каталога недоступен.")
        rows=c.execute("""SELECT m.id,m.name,m.unit,m.price_kgs,m.coverage_per_unit,m.waste_percent,
            m.source,m.price_date,m.is_placeholder
            FROM material_dependencies d JOIN materials m ON m.id=d.child_material_id
            WHERE d.parent_material_id=? ORDER BY m.name""",(material_id,)).fetchall()
    return {"selected_material":dict(parent),"recommended_materials":[{**dict(r),"is_placeholder":bool(r["is_placeholder"])} for r in rows]}

@app.get("/labor-rates", response_model=list[dict])
def labor_rates():
    with get_conn() as c:
        rows=c.execute("SELECT work_code,unit,min_price,max_price,source,price_date,is_placeholder FROM labor_rates ORDER BY work_code").fetchall()
    return [{**dict(r),"is_placeholder":bool(r["is_placeholder"])} for r in rows]

@app.get("/analytics/catalog-quality", response_model=dict)
def catalog_quality_analytics():
    """Transparent analytics for the material/labor catalogue; demo rows are never presented as market facts."""
    with get_conn() as c:
        material_rows=c.execute("""SELECT compatible_surface AS surface, category,
            COUNT(*) AS total,
            SUM(CASE WHEN price_kgs IS NOT NULL AND COALESCE(is_placeholder,0)=0 THEN 1 ELSE 0 END) AS sourced_estimates,
            SUM(CASE WHEN COALESCE(is_placeholder,0)=1 THEN 1 ELSE 0 END) AS demo_rows,
            SUM(CASE WHEN price_kgs IS NULL THEN 1 ELSE 0 END) AS missing_prices,
            SUM(CASE WHEN coverage_per_unit IS NULL OR coverage_per_unit<=0 THEN 1 ELSE 0 END) AS missing_consumption
            FROM materials WHERE source IS NULL OR source != 'legacy catalog; unverified'
            GROUP BY compatible_surface, category ORDER BY compatible_surface, category""").fetchall()
        totals=c.execute("""SELECT COUNT(*) total,
            SUM(CASE WHEN price_kgs IS NOT NULL AND COALESCE(is_placeholder,0)=0 THEN 1 ELSE 0 END) sourced_estimates,
            SUM(CASE WHEN COALESCE(is_placeholder,0)=1 THEN 1 ELSE 0 END) demo_rows,
            SUM(CASE WHEN price_kgs IS NULL THEN 1 ELSE 0 END) missing_prices,
            SUM(CASE WHEN coverage_per_unit IS NULL OR coverage_per_unit<=0 THEN 1 ELSE 0 END) missing_consumption
            FROM materials WHERE source IS NULL OR source != 'legacy catalog; unverified'""").fetchone()
        labor=c.execute("SELECT COUNT(*) total, SUM(CASE WHEN COALESCE(is_placeholder,0)=0 THEN 1 ELSE 0 END) verified, SUM(CASE WHEN COALESCE(is_placeholder,0)=1 THEN 1 ELSE 0 END) demo FROM labor_rates").fetchone()
    t={k:int(totals[k] or 0) for k in ("total","sourced_estimates","demo_rows","missing_prices","missing_consumption")}
    return {"dataset":"Smart Renovation material and labor catalogue",
        "totals":t,"labor_rates":{"total":int(labor["total"] or 0),"market_estimates":int(labor["verified"] or 0),"demo":int(labor["demo"] or 0)},
        "groups":[{**dict(r),**{k:int(r[k] or 0) for k in ("total","sourced_estimates","demo_rows","missing_prices","missing_consumption")}} for r in material_rows],
        "quality":{"market_estimate_coverage":round(t["sourced_estimates"]/t["total"],4) if t["total"] else 0,
                   "consumption_data_coverage":round((t["total"]-t["missing_consumption"])/t["total"],4) if t["total"] else 0},
        "warning":"Prices are indicative estimates from public Bishkek listings and service price lists, checked 2026-12-17. Confirm current price, stock, delivery and scope with the seller or contractor; they are not binding quotes."}
SOURCE_LINKS = {
    "ПлитТорг": "https://plittorg.kg/",
    "Главный Склад": "https://glavsklad.kg/",
    "Glavny Sklad": "https://glavsklad.kg/",
    "Lalafo": "https://lalafo.kg/bishkek",
    "Bazar.kg": "https://bazar.kg/",
    "Flagma": "https://flagma-kg.com/",
    "servisi.kg": "https://servisi.kg/",
    "flat.kg": "https://flat.kg/",
    "Mastera.kg": "https://mastera.kg/",
}
def source_url(source):
    if not source: return None
    for label, url in SOURCE_LINKS.items():
        if label.lower() in source.lower(): return url
    return None

LABOR_CODE={"wall":"wall_finish","floor":"floor_finish","ceiling":"ceiling_finish"}
def summarize_costs(purchases,labor_items,unpriced):
    """Сводка стоимости: материалы + максимальная ориентировочная стоимость работ."""
    ok=[x for x in purchases if x["status"]=="ok"]
    sourced=sum(x["estimated_total_kgs"] for x in ok if not x["is_placeholder"])
    demo=sum(x["estimated_total_kgs"] for x in ok if x["is_placeholder"])
    materials=sourced+demo
    labor_total=float(Decimal(str(sum(x["price_kgs"] for x in labor_items))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    any_demo=any(x["is_placeholder"] for x in ok) or any(x["is_placeholder"] for x in labor_items)
    return {"currency":"KGS",
        "materials":{"market_estimate_kgs":sourced,"verified_kgs":0,"demo_kgs":demo,"total_kgs":materials},
        "labor":{"total_kgs":labor_total,"is_placeholder":any(x["is_placeholder"] for x in labor_items),"items":labor_items},
        "unpriced_items":unpriced,
        "total":{"total_kgs":round(materials+labor_total,2),"is_complete":not unpriced},
        "price_mode":"DEMO_ONLY" if any_demo else ("MARKET_ESTIMATE" if (ok or labor_items) else "NO_PRICES")}
@app.post("/estimate", response_model=dict)
def estimate(req:EstimateRequest):
    plan=build_plan(req.scenario,req.surfaces,req.needs_electrical,req.needs_plumbing,req.include_delivery,req.include_waste_removal)
    purchases=[]; warnings=[]; unpriced=[]; labor_items=[]
    with get_conn() as c:
        for s in req.surfaces:
            if s.material_id is None:
                warnings.append(f"Для поверхности «{s.surface}» материал ещё не выбран: стоимость материалов не включена.")
                unpriced.append(f"Поверхность «{s.surface}»: материал не выбран"); continue
            item=calc(c,s.material_id,s.area_m2,s.waste_percent,s.perimeter_m,s.surface,s.condition)
            item.update({"surface":s.surface,"area_m2":s.area_m2,"role":"main_material"}); purchases.append(item)
            cat=c.execute("SELECT category FROM materials WHERE id=?",(s.material_id,)).fetchone()
            if cat and cat["category"] and cat["category"]!="finish":
                warnings.append(f"«{item['name']}» — вспомогательный материал, а не чистовая отделка поверхности «{s.surface}». В смете не будет самой отделки (краски, плитки, ламината, потолка): выберите основной материал.")
            deps=c.execute("SELECT m.id,m.name FROM material_dependencies d JOIN materials m ON m.id=d.child_material_id WHERE d.parent_material_id=? ORDER BY m.name",(s.material_id,)).fetchall()
            # A finish material may have optional preparation accessories.
            # Good walls do not automatically receive finishing putty; primer remains.
            dep_ids = {row["id"] for row in deps
                       if not (s.surface == "wall" and s.condition in ("ready", "good")
                               and row["name"] == "Шпаклёвка финишная 25 кг")}
            # On damaged walls include a base plaster layer before primer/putty/paint.
            if s.surface == "wall" and s.condition in ("unfinished", "needs_repair", "poor"):
                # Base plaster is included for unfinished walls as well as damaged walls.
                plaster = c.execute("SELECT id FROM materials WHERE name='Штукатурка гипсовая 30 кг' AND compatible_surface='wall' ORDER BY id LIMIT 1").fetchone()
                if plaster: dep_ids.add(plaster["id"])
            for dep_id in sorted(dep_ids):
                di=calc(c,dep_id,s.area_m2,None,s.perimeter_m,s.surface,s.condition)
                di.update({"surface":s.surface,"area_m2":s.area_m2,"role":"recommended_accessory"}); purchases.append(di)
        # Работы зависят от площади, а не от выбранного материала, поэтому считаются для каждой поверхности.
        for s in req.surfaces:
            code=LABOR_CODE[s.surface]
            rate=c.execute("SELECT min_price,max_price,unit,is_placeholder,source,price_date FROM labor_rates WHERE work_code=?",(code,)).fetchone()
            if rate is None:
                warnings.append(f"Нет ставки работ для поверхности «{s.surface}»: работы не включены в итог."); unpriced.append(f"Работы: {s.surface}"); continue
            labor_items.append({"surface":s.surface,"work_code":code,"work_name":"Чистовая отделка","area_m2":s.area_m2,"unit":rate["unit"],
                "price_kgs":float(Decimal(str(s.area_m2 * rate["max_price"])).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),"price_basis":"maximum_rate","is_placeholder":bool(rate["is_placeholder"]),
                "source":rate["source"],"source_url":source_url(rate["source"]),"price_date":rate["price_date"]})
            if s.condition not in ("ready", "good") and s.surface == "wall":
                prep=c.execute("SELECT min_price,max_price,unit,is_placeholder,source,price_date FROM labor_rates WHERE work_code='preparation'").fetchone()
                if prep:
                    labor_items.append({"surface":s.surface,"work_code":"preparation","work_name":"Подготовка основания","area_m2":s.area_m2,"unit":prep["unit"],
                        "price_kgs":float(Decimal(str(s.area_m2 * prep["max_price"])).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),"price_basis":"maximum_rate","is_placeholder":bool(prep["is_placeholder"]),
                        "source":prep["source"],"source_url":source_url(prep["source"]),"price_date":prep["price_date"]})
    for x in purchases:
        if x.get("consumption_source_note"):
            warnings.append(f"Расход «{x['name']}»: {x['consumption_source_note']}")
        if x["status"]!="ok":
            unpriced.append(f"{x['name']} ({x['surface']})")
            warnings.append(f"«{x['name']}»: {x['note']}")
    if purchases:
        warnings.append("Расход рассчитывается по техническим данным конкретного продукта, если они доступны. Для товаров без открытой нормы применяются явно отмеченные плановые допущения; плановая толщина слоя выбирается системой по выбранному состоянию поверхности и не требует ввода пользователем. Перед закупкой сверьте норму с упаковкой выбранного товара.")
    # Enrich surface-specific plan stages with the exact purchase-list entries
    # returned by the same estimate calculation (no duplicate price logic).
    for stage in plan:
        if stage.get("code") in ("wall_finish", "floor_finish", "ceiling_finish"):
            stage["materials"] = [
                {"material_id": item["material_id"], "name": item["name"],
                 "quantity": item["purchase_quantity"], "unit": item["unit"],
                 "status": item["status"], "role": item["role"]}
                for item in purchases if item["surface"] == stage["surface"]
            ]
    costs=summarize_costs(purchases,labor_items,unpriced)
    if costs["price_mode"]=="MARKET_ESTIMATE":
        warnings.append("Цены — ориентиры по открытым прайсам Бишкека на 17.12.2026, а не гарантированная оферта. Уточните наличие, доставку и точную стоимость у продавца/мастера.")
    if labor_items:
        warnings.append("Для работ используется максимальная ставка из имеющегося диапазона. Это консервативная ориентировочная оценка, а не подтверждённая цена конкретного подрядчика.")
    not_priced = []
    not_included_codes = []
    if req.include_delivery: not_priced.append("доставка"); not_included_codes.append("delivery")
    if req.include_waste_removal: not_priced.append("вывоз мусора"); not_included_codes.append("waste_removal")
    if req.needs_electrical: not_priced.append("электрика"); not_included_codes.append("electrical")
    if req.needs_plumbing: not_priced.append("сантехника"); not_included_codes.append("plumbing")
    if not_priced:
        warnings.append("Не включено в сумму: " + ", ".join(not_priced) + " — в каталоге пока нет подтверждённых тарифов.")
        unpriced.extend([f"Работы/услуги без тарифа: {name}" for name in not_priced])
    costs = summarize_costs(purchases, labor_items, unpriced)
    costs["not_included"] = not_included_codes
    return {"scenario":req.scenario,"room_type":req.room_type,"surfaces":[s.model_dump() for s in req.surfaces],"plan":plan,"purchase_list":purchases,"costs":costs,"warnings":warnings,"is_preliminary":True,"price_mode":costs["price_mode"]}
@app.post("/export/pdf")
def export_renovation_pdf(payload: dict):
    if not isinstance(payload, dict) or not payload.get("plan"):
        raise HTTPException(422, "Нет данных плана для экспорта.")
    try:
        pdf_bytes = build_renovation_pdf(payload)
    except Exception as exc:
        raise HTTPException(500, f"Не удалось сформировать PDF: {exc}") from exc
    filename = "smart-renovation-plan.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

@app.post("/check-estimate", response_model=dict)
async def check_estimate(file:UploadFile=File(...),room_type:str|None=Form(None),area_m2:float|None=Form(None)):
    name=file.filename or ""
    suffix=Path(name).suffix.lower()
    allowed={".pdf",".jpg",".jpeg",".png",".webp"}
    if suffix not in allowed:
        raise HTTPException(415,"Поддерживаются PDF, JPG, PNG и WEBP")
    data=await file.read(MAX_PDF_BYTES+1)
    if len(data)>MAX_PDF_BYTES:
        raise HTTPException(413,"Размер файла не должен превышать 10 МБ")
    ocr_pages=0
    page_count=1
    try:
        if suffix==".pdf":
            text,page_count,ocr_pages=extract_text_from_pdf(data)
            source_type="pdf"
        else:
            text=extract_text_from_image(data)
            source_type="image"
            ocr_pages=1
    except PDFParseError as e:
        raise HTTPException(422,str(e)) from e
    return {"status":"processed","filename":name,"source_type":source_type,"page_count":page_count,"ocr_pages":ocr_pages,"room_type":room_type,"area_m2":area_m2,"raw_text":text,"analysis":inspect_estimate_text(text),"limitations":["Распознавание текста выполняется локально через OCR; качество зависит от чёткости, освещения и ориентации документа.","Проверка арифметики и разделов предварительная: распознанные позиции нужно сверить с оригиналом.","Сравнение с актуальными рыночными ценами пока не подключено.","Отсутствие раздела в смете не доказывает, что работа необходима."]}


# --- User accounts and automatic project persistence ---
security = HTTPBearer(auto_error=False)

def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 240000).hex()
    return f"{salt}${digest}"

def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected = stored.split("$", 1)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 240000).hex()
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False

def _current_user(credentials: HTTPAuthorizationCredentials | None = Depends(security)):
    if not credentials:
        raise HTTPException(401, "Войдите в аккаунт, чтобы сохранять проект.")
    with get_conn() as c:
        row = c.execute("""SELECT u.id,u.email FROM auth_tokens t JOIN users u ON u.id=t.user_id
            WHERE t.token=? AND t.expires_at>?""", (credentials.credentials, datetime.now(timezone.utc).isoformat())).fetchone()
    if not row:
        raise HTTPException(401, "Сессия истекла. Войдите снова.")
    return dict(row)

@app.post("/auth/register")
def register(payload: dict):
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "Введите корректный email.")
    if len(password) < 8:
        raise HTTPException(422, "Пароль должен содержать минимум 8 символов.")
    token = secrets.token_urlsafe(36)
    with get_conn() as c:
        try:
            cur = c.execute("INSERT INTO users(email,password_hash) VALUES(?,?)", (email, _hash_password(password)))
        except Exception as exc:
            if "UNIQUE" in str(exc): raise HTTPException(409, "Аккаунт с таким email уже существует.")
            raise
        uid = cur.lastrowid
        c.execute("INSERT INTO auth_tokens(token,user_id,expires_at) VALUES(?,?,?)", (token, uid, (datetime.now(timezone.utc)+timedelta(days=30)).isoformat()))
    return {"token": token, "user": {"id": uid, "email": email}}

@app.post("/auth/login")
def login(payload: dict):
    email = str(payload.get("email", "")).strip().lower(); password = str(payload.get("password", ""))
    with get_conn() as c:
        user = c.execute("SELECT id,email,password_hash FROM users WHERE email=?", (email,)).fetchone()
        if not user or not _verify_password(password, user["password_hash"]):
            raise HTTPException(401, "Неверный email или пароль.")
        token = secrets.token_urlsafe(36)
        c.execute("INSERT INTO auth_tokens(token,user_id,expires_at) VALUES(?,?,?)", (token, user["id"], (datetime.now(timezone.utc)+timedelta(days=30)).isoformat()))
    return {"token": token, "user": {"id": user["id"], "email": user["email"]}}

@app.get("/auth/me")
def auth_me(user=Depends(_current_user)):
    return {"user": user}

@app.post("/auth/logout")
def logout(credentials: HTTPAuthorizationCredentials | None = Depends(security), user=Depends(_current_user)):
    with get_conn() as c: c.execute("DELETE FROM auth_tokens WHERE token=?", (credentials.credentials,))
    return {"status": "ok"}

@app.get("/projects/current")
def get_current_project(user=Depends(_current_user)):
    with get_conn() as c:
        row = c.execute("SELECT id,title,project_data,updated_at FROM user_projects WHERE user_id=? ORDER BY updated_at DESC,id DESC LIMIT 1", (user["id"],)).fetchone()
        if not row: return {"project": None}
        return {"project": {"id": row["id"], "title": row["title"], "data": json.loads(row["project_data"]), "updated_at": row["updated_at"]}}

@app.put("/projects/current")
def save_current_project(payload: dict, user=Depends(_current_user)):
    data = payload.get("data")
    if not isinstance(data, dict): raise HTTPException(422, "Данные проекта должны быть объектом.")
    encoded = json.dumps(data, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 2_000_000: raise HTTPException(413, "Проект слишком большой.")
    title = str(payload.get("title") or "Мой ремонт")[:120]
    with get_conn() as c:
        row = c.execute("SELECT id FROM user_projects WHERE user_id=? ORDER BY updated_at DESC,id DESC LIMIT 1", (user["id"],)).fetchone()
        if row:
            c.execute("UPDATE user_projects SET title=?,project_data=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?", (title, encoded, row["id"], user["id"]))
            project_id = row["id"]
        else:
            cur = c.execute("INSERT INTO user_projects(user_id,title,project_data) VALUES(?,?,?)", (user["id"], title, encoded))
            project_id = cur.lastrowid
    return {"status": "saved", "project_id": project_id}


# --- Free photo material preview (OpenCV perspective texture overlay) ---
from fastapi import UploadFile, File, Form
from fastapi.responses import Response
import numpy as np
try:
    import cv2
except ImportError:  # Clear runtime error if optional image dependency is not installed
    cv2 = None

VISUALIZER_MAX_BYTES = 8 * 1024 * 1024
from texture_preview import apply_material as _apply_material_preview, MATERIALS as _PREVIEW_MATERIALS

def _make_texture(kind: str, width: int, height: int):
    """Generate repeatable illustrative material samples locally with OpenCV."""
    width, height = max(64, min(width, 2048)), max(64, min(height, 2048))
    palettes = {
        "wood": (145, 174, 204), "wood-light": (185, 211, 235), "wood-dark": (65, 91, 125),
        "tile": (205, 210, 216), "tile-large": (224, 226, 226), "marble": (226, 230, 234),
        "paint-white": (235, 237, 239), "paint-beige": (198, 218, 235),
        "paint-sage": (145, 171, 153), "paint-blue": (184, 157, 126),
        "wallpaper": (222, 228, 235), "wallpaper-floral": (218, 225, 233),
        "wallpaper-linen": (204, 213, 220), "concrete": (153, 158, 162),
        "brick": (92, 119, 165), "terrazzo": (218, 222, 225),
        "herringbone": (150, 178, 207), "ceiling-white": (242, 243, 244),
    }
    tile = np.full((height, width, 3), palettes.get(kind, (220, 220, 220)), dtype=np.uint8)
    if kind in ("wood", "wood-light", "wood-dark"):
        # More legible illustrative oak boards: each plank has its own tone,
        # fine grain and staggered joints instead of one flat brown rectangle.
        rng = np.random.default_rng({"wood": 21, "wood-light": 22, "wood-dark": 23}[kind])
        plank_h = max(42, height // 7)
        plank_w = max(90, width // 4)
        base = np.array(palettes[kind], dtype=np.float32)
        for row, y0 in enumerate(range(0, height, plank_h)):
            y1 = min(height, y0 + plank_h)
            offset = -(plank_w // 2) if row % 2 else 0
            col = 0
            for x0 in range(offset, width, plank_w):
                x1 = min(width, x0 + plank_w)
                left, right = max(0, x0), max(0, x1)
                if right <= left:
                    continue
                tone = base + rng.normal(0, 5.5)
                tile[y0:y1, left:right] = np.clip(tone, 0, 255).astype(np.uint8)
                ph, pw = y1-y0, right-left
                # Low-frequency tonal movement and fine longitudinal grain.
                noise = rng.normal(0, 2.2, (ph, pw)).astype(np.float32)
                noise = cv2.GaussianBlur(noise, (0, 0), 2.2)
                grain = np.zeros((ph, pw), dtype=np.float32)
                for g in range(9):
                    gy = int((g + 0.5) * ph / 10 + rng.integers(-2, 3))
                    amplitude = float(rng.uniform(0.8, 2.8))
                    phase = float(rng.uniform(0, 6.28))
                    xs = np.arange(pw, dtype=np.float32)
                    curve = gy + np.sin(xs / max(10, pw / 4) + phase) * amplitude
                    for xx, yy in enumerate(curve.astype(int)):
                        if 0 <= yy < ph:
                            grain[yy, xx] -= float(rng.uniform(5.0, 11.0))
                # A few fine, gently wavy grain strokes make the material read as oak.
                for g in range(4):
                    gy = int(rng.integers(4, max(5, ph-4)))
                    points = []
                    phase = float(rng.uniform(0, 6.28))
                    for xx in range(0, pw, max(2, pw//90)):
                        yy = int(gy + np.sin(xx/max(8,pw/6)+phase)*rng.uniform(1.0,2.5))
                        points.append([xx, max(0,min(ph-1,yy))])
                    if len(points) > 1:
                        cv2.polylines(tile[y0:y1, left:right], [np.asarray(points,np.int32)], False,
                                     tuple(max(0,int(c)-12) for c in base), 1, cv2.LINE_AA)
                detail = noise + grain
                for channel in range(3):
                    tile[y0:y1, left:right, channel] = np.clip(
                        tile[y0:y1, left:right, channel].astype(np.float32) + detail, 0, 255
                    ).astype(np.uint8)
                # Fine seams and a soft edge highlight give each board volume.
                cv2.line(tile, (left, y0), (right-1, y0), tuple(max(0, int(c)-28) for c in base), 2, cv2.LINE_AA)
                if x0 >= 0:
                    cv2.line(tile, (x0, y0), (x0, y1-1), tuple(max(0, int(c)-25) for c in base), 2, cv2.LINE_AA)
                col += 1
        # Subtle overall grain so seams do not dominate the surface.
        fine = rng.normal(0, 1.2, (height, width, 1))
        tile = np.clip(tile.astype(np.float32) + fine, 0, 255).astype(np.uint8)
    elif kind == "herringbone":
        # A distinct parquet block pattern rather than ordinary straight boards.
        rng = np.random.default_rng(24)
        base = np.array(palettes[kind], dtype=np.float32)
        block_w = max(28, width // 13)
        block_h = max(56, height // 7)
        tile[:] = np.clip(base, 0, 255).astype(np.uint8)
        for y in range(-height, height * 2, block_h):
            for x in range(-width, width * 2, block_w):
                tone = np.clip(base + rng.normal(0, 7), 0, 255).astype(np.uint8).tolist()
                # Alternating vertical/horizontal short blocks form a readable herringbone motif.
                cell = ((x // block_w) + (y // block_h)) % 2
                if cell == 0:
                    poly = np.array([[x,y],[x+block_w,y],[x+block_w,y+block_h//2],[x,y+block_h//2]], np.int32)
                else:
                    poly = np.array([[x,y],[x+block_w//2,y],[x+block_w//2,y+block_h],[x,y+block_h]], np.int32)
                cv2.fillPoly(tile, [poly], tone)
                cv2.polylines(tile, [poly], True, tuple(max(0,int(c)-35) for c in base), 2, cv2.LINE_AA)
    elif kind in ("tile", "tile-large", "marble", "terrazzo"):
        sx, sy = (max(48,width//4), max(48,height//4)) if kind == "tile" else (max(90,width//3), max(90,height//3))
        for y in range(0, height+sy, sy):
            cv2.line(tile,(0,y),(width-1,y),(155,160,165),2,cv2.LINE_AA)
            for x in range(0,width+sx,sx): cv2.line(tile,(x,y),(x,min(height-1,y+sy)),(155,160,165),2,cv2.LINE_AA)
        if kind == "marble":
            for i in range(12):
                x=(i*173)%width
                cv2.polylines(tile,[np.array([[x,0],[max(0,x-25),height//3],[min(width-1,x+45),2*height//3],[min(width-1,x+15),height-1]],np.int32)],False,(190,195,200),2,cv2.LINE_AA)
        if kind == "terrazzo":
            for i in range(180):
                x=(i*97)%width; y=(i*53)%height
                cv2.circle(tile,(x,y),1+(i%3),(150+(i%70),155+(i%65),160+(i%60)),-1)
    elif kind == "brick":
        sh=max(28,height//8); sw=max(50,width//5)
        for y in range(0,height+sh,sh):
            off=sw//2 if (y//sh)%2 else 0
            cv2.line(tile,(0,y),(width,y),(205,205,205),3)
            for x in range(off,width+sw,sw): cv2.line(tile,(x,y),(x,y+sh),(205,205,205),3)
    elif kind in ("wallpaper", "wallpaper-floral", "wallpaper-linen"):
        for x in range(0,width, max(14,width//35)):
            cv2.line(tile,(x,0),(x,height-1),(max(0,int(tile[0,0,0])-15),max(0,int(tile[0,0,1])-15),max(0,int(tile[0,0,2])-15)),1)
        if kind == "wallpaper-floral":
            for y in range(20,height,90):
                for x in range(25,width,90):
                    cv2.circle(tile,(x,y),10,(175,145,190),1,cv2.LINE_AA)
                    cv2.circle(tile,(x,y),3,(150,165,185),-1)
        if kind == "wallpaper-linen":
            for y in range(0,height,4): cv2.line(tile,(0,y),(width-1,y),(190,198,205),1)
    elif kind == "concrete":
        noise=np.random.default_rng(7).normal(0,7,(height,width,1))
        tile=np.clip(tile.astype(np.float32)+noise,0,255).astype(np.uint8)
    return tile


# --- Promptable AI segmentation: SAM 2 (optional; first use downloads open model weights) ---
_SAM2 = None
_SAM2_ERROR = None
SAM2_MODEL_ID = "facebook/sam2.1-hiera-small"

def _get_sam2():
    global _SAM2, _SAM2_ERROR
    if _SAM2 is not None:
        return _SAM2
    if _SAM2_ERROR:
        raise HTTPException(503, _SAM2_ERROR)
    try:
        import torch
        from transformers import Sam2Model, Sam2Processor
        device = "cuda" if torch.cuda.is_available() else "cpu"
        processor = Sam2Processor.from_pretrained(SAM2_MODEL_ID)
        model = Sam2Model.from_pretrained(SAM2_MODEL_ID).to(device)
        model.eval()
        _SAM2 = (torch, processor, model, device)
        return _SAM2
    except Exception as exc:
        _SAM2_ERROR = ("SAM 2 пока недоступна. Установите backend/requirements-vision.txt; "
                       "при первом запуске требуется интернет для загрузки весов. "
                       f"Причина: {type(exc).__name__}: {str(exc)[:160]}")
        raise HTTPException(503, _SAM2_ERROR) from exc

@app.post("/visualize/sam2-segment", response_model=dict)
async def sam2_segment(file: UploadFile = File(...), points: str = Form(...), labels: str = Form("")):
    """Promptable segmentation from positive/negative clicks. Coordinates are normalized 0..1."""
    from PIL import Image
    raw = await file.read(VISUALIZER_MAX_BYTES + 1)
    if len(raw) > VISUALIZER_MAX_BYTES:
        raise HTTPException(413, "Фото должно быть не больше 8 МБ.")
    try:
        pil = Image.open(__import__('io').BytesIO(raw)).convert("RGB")
        pts = json.loads(points)
        lbls = json.loads(labels) if labels.strip() else [1] * len(pts)
    except Exception as exc:
        raise HTTPException(422, "Не удалось прочитать фото или координаты точек.") from exc
    if not isinstance(pts, list) or not 1 <= len(pts) <= 20 or not isinstance(lbls, list) or len(lbls) != len(pts):
        raise HTTPException(422, "Передайте от 1 до 20 точек и соответствующие метки.")
    coords=[]
    for point, label in zip(pts, lbls):
        if (not isinstance(point, (list, tuple)) or len(point) != 2 or
            not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in point) or label not in (0,1)):
            raise HTTPException(422, "Точки должны иметь координаты 0..1, метки: 1 — объект, 0 — фон.")
        coords.append([int(round(point[0] * (pil.width - 1))), int(round(point[1] * (pil.height - 1)))])
    torch, processor, model, device = _get_sam2()
    inputs = processor(images=pil, input_points=[[coords]], input_labels=[[lbls]], return_tensors="pt").to(device)
    with torch.inference_mode():
        outputs = model(**inputs, multimask_output=True)
        masks = processor.post_process_masks(outputs.pred_masks.cpu(), inputs["original_sizes"].cpu())[0][0]
        scores = outputs.iou_scores[0, 0].detach().cpu().numpy()
    best_idx = int(scores.argmax())
    mask = masks[best_idx].numpy().astype("uint8")
    # Compact polygon response so the React editor can store it as its existing normalized contour.
    if cv2 is None:
        raise HTTPException(503, "OpenCV не установлен.")
    mask_u8 = (mask > 0).astype("uint8") * 255
    contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        raise HTTPException(422, "SAM 2 не смогла выделить объект по указанным точкам.")
    contour=max(contours, key=cv2.contourArea)
    if cv2.contourArea(contour) < 40:
        raise HTTPException(422, "Выделенная область слишком мала. Попробуйте другую точку.")
    epsilon=max(1.5, 0.004*cv2.arcLength(contour, True))
    approx=cv2.approxPolyDP(contour, epsilon, True).reshape(-1,2)
    if len(approx)>80:
        approx=cv2.approxPolyDP(contour, 0.012*cv2.arcLength(contour, True), True).reshape(-1,2)
    polygon=[[round(float(x)/max(1,pil.width-1),5), round(float(y)/max(1,pil.height-1),5)] for x,y in approx]
    return {"model":SAM2_MODEL_ID,"points":polygon,"score":round(float(scores[best_idx]),4),
            "mask_area_ratio":round(float((mask>0).mean()),5),"image_width":pil.width,"image_height":pil.height,
            "note":"SAM 2 mask is a proposal. Review and correct its boundary before applying a finish."}

# --- Optional local semantic segmentation (no paid API; model downloads on first use) ---
_SEGMENTER = None
_SEGMENTER_ERROR = None
SEGMENTATION_MODEL = "nvidia/segformer-b0-finetuned-ade-512-512"

def _get_segmenter():
    global _SEGMENTER, _SEGMENTER_ERROR
    if _SEGMENTER is not None:
        return _SEGMENTER
    if _SEGMENTER_ERROR:
        raise HTTPException(503, _SEGMENTER_ERROR)
    try:
        import torch
        from transformers import AutoImageProcessor, SegformerForSemanticSegmentation
        processor = AutoImageProcessor.from_pretrained(SEGMENTATION_MODEL)
        model = SegformerForSemanticSegmentation.from_pretrained(SEGMENTATION_MODEL)
        model.eval()
        _SEGMENTER = (torch, processor, model)
        return _SEGMENTER
    except Exception as exc:
        _SEGMENTER_ERROR = (
            "Автораспознавание пока недоступно. Установите backend/requirements-vision.txt "
            "и проверьте подключение к интернету для первой загрузки модели. "
            f"Подробности: {type(exc).__name__}: {str(exc)[:180]}"
        )
        raise HTTPException(503, _SEGMENTER_ERROR) from exc

@app.post("/visualize/detect-surfaces")
async def detect_surfaces(file: UploadFile = File(...)):
    """Find approximate wall/floor regions using a free local ADE20K segmentation model."""
    if cv2 is None:
        raise HTTPException(503, "OpenCV не установлен. Установите зависимости backend.")
    raw = await file.read(VISUALIZER_MAX_BYTES + 1)
    if len(raw) > VISUALIZER_MAX_BYTES:
        raise HTTPException(413, "Фото должно быть не больше 8 МБ.")
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR) if raw else None
    if image is None:
        raise HTTPException(415, "Не удалось прочитать фото. Загрузите JPG, PNG или WEBP.")
    h, w = image.shape[:2]
    if w * h > 4_000_000:
        scale = (4_000_000 / (w * h)) ** 0.5
        image = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        h, w = image.shape[:2]
    torch, processor, model = _get_segmenter()
    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    inputs = processor(images=rgb, return_tensors="pt")
    with torch.inference_mode():
        logits = model(**inputs).logits
        logits = torch.nn.functional.interpolate(logits, size=(h, w), mode="bilinear", align_corners=False)
        probabilities = torch.softmax(logits, dim=1)[0]
        labels = probabilities.argmax(dim=0).cpu().numpy().astype(np.uint8)
    id2label = model.config.id2label
    found = {}
    diagnostics = {}
    for surface in ("floor", "wall", "ceiling"):
        class_ids = [int(idx) for idx, label in id2label.items() if surface in str(label).lower()]
        if not class_ids:
            continue
        binary = np.isin(labels, class_ids)
        mask = binary.astype(np.uint8) * 255
        area_ratio = float(binary.mean())
        if not binary.any():
            continue
        class_probability = probabilities[class_ids].sum(dim=0).cpu().numpy()
        confidence = float(class_probability[binary].mean())
        diagnostics[surface] = {"confidence": round(confidence, 3), "area_ratio": round(area_ratio, 3)}
        kernel = np.ones((5, 5), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue
        contour = max(contours, key=cv2.contourArea)
        if cv2.contourArea(contour) < max(100, h * w * 0.008):
            continue
        epsilon = max(2.0, 0.008 * cv2.arcLength(contour, True))
        approx = cv2.approxPolyDP(contour, epsilon, True).reshape(-1, 2)
        if len(approx) < 4:
            hull = cv2.convexHull(contour)
            approx = cv2.approxPolyDP(hull, epsilon, True).reshape(-1, 2)
        if len(approx) > 24:
            approx = cv2.approxPolyDP(contour, 0.025 * cv2.arcLength(contour, True), True).reshape(-1, 2)
        if len(approx) >= 4 and len(approx) <= 30:
            found[surface] = [[round(float(x) / max(1, w - 1), 5), round(float(y) / max(1, h - 1), 5)] for x, y in approx]
    # Detect common foreground objects that should be kept free of new finishes.
    # ADE20K labels vary by checkpoint; match only classes actually present.
    protected_objects = []
    object_terms = ("window", "door", "bed", "sofa", "chair", "table", "cabinet", "wardrobe",
                    "curtain", "lamp", "television", "tv", "refrigerator", "picture", "painting",
                    "shelf", "bookcase", "toilet", "bathtub", "sink", "fireplace", "radiator")
    for class_id, label in id2label.items():
        label_text = str(label).lower()
        if not any(term in label_text for term in object_terms):
            continue
        binary = (labels == int(class_id)).astype(np.uint8) * 255
        binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:8]:
            if cv2.contourArea(contour) < max(80, h * w * 0.0015):
                continue
            epsilon = max(2.0, 0.012 * cv2.arcLength(contour, True))
            approx = cv2.approxPolyDP(contour, epsilon, True).reshape(-1, 2)
            if len(approx) < 3:
                continue
            if len(approx) > 40:
                approx = cv2.approxPolyDP(contour, 0.03 * cv2.arcLength(contour, True), True).reshape(-1, 2)
            protected_objects.append({
                "label": str(label),
                "points": [[round(float(x) / max(1, w - 1), 5), round(float(y) / max(1, h - 1), 5)] for x, y in approx]
            })
    return {"model": SEGMENTATION_MODEL, "surfaces": found, "diagnostics": diagnostics,
            "protected_objects": protected_objects,
            "image_width": w, "image_height": h,
            "message": "Автоматические маски приблизительные. Проверьте поверхности и найденные объекты."}

@app.post("/visualize/apply-texture")
async def apply_texture(
    file: UploadFile = File(...),
    regions: str | None = Form(None),
    protected: str | None = Form(None),
    points: str | None = Form(None),
    texture: str | None = Form(None),
):
    """Apply one or more surface materials; protected polygons are left untouched."""
    if cv2 is None:
        raise HTTPException(503, "OpenCV не установлен. Установите зависимости backend.")
    raw = await file.read(VISUALIZER_MAX_BYTES + 1)
    if len(raw) > VISUALIZER_MAX_BYTES:
        raise HTTPException(413, "Фото должно быть не больше 8 МБ.")
    if not raw:
        raise HTTPException(400, "Файл пустой.")
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise HTTPException(415, "Не удалось прочитать изображение. Загрузите JPG, PNG или WEBP.")
    h, w = image.shape[:2]
    if max(w, h) > 3000:  # предпросмотр считается на кадре до 3000 px по длинной стороне
        scale = 3000 / max(w, h)
        image = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        h, w = image.shape[:2]
    try:
        region_list = json.loads(regions) if regions else [{"surface": "floor", "texture": texture or "wood", "points": json.loads(points or "[]")}]
        protected_list = json.loads(protected) if protected else []
    except Exception as exc:
        raise HTTPException(422, "Данные областей некорректны.") from exc
    allowed = {"wood", "wood-light", "wood-dark", "tile", "tile-large", "marble", "paint-white", "paint-beige", "paint-sage", "paint-blue", "wallpaper", "concrete", "brick", "terrazzo", "herringbone", "ceiling-white", "wallpaper-floral", "wallpaper-linen"}
    if not isinstance(region_list, list) or len(region_list) > 3:
        raise HTTPException(422, "Можно обработать до трёх поверхностей за один раз.")
    protect_mask = np.zeros((h, w), dtype=np.uint8)
    def make_poly(points_value):
        poly = np.asarray(points_value, dtype=np.float32)
        if poly.ndim != 2 or poly.shape[1] != 2 or len(poly) < 3 or len(poly) > 60 or not np.isfinite(poly).all() or np.any(poly < 0) or np.any(poly > 1):
            raise HTTPException(422, "Контур должен содержать от 3 до 60 точек внутри фото.")
        poly[:, 0] *= (w - 1); poly[:, 1] *= (h - 1)
        return poly.astype(np.int32)
    for item in protected_list:
        poly = make_poly(item)
        cv2.fillPoly(protect_mask, [poly], 255)
    result = image.copy()
    for region in region_list:
        if not isinstance(region, dict) or region.get("texture") not in allowed:
            raise HTTPException(422, "Неизвестный материал поверхности.")
        poly = make_poly(region.get("points", []))
        mask = np.zeros((h, w), dtype=np.uint8)
        cv2.fillPoly(mask, [poly], 255)
        # User corrections: paint adds to the surface mask, erase removes from it.
        strokes = region.get("strokes", [])
        if isinstance(strokes, list):
            for stroke in strokes[:300]:
                if not isinstance(stroke, dict) or stroke.get("tool") not in ("brush", "eraser"):
                    continue
                raw_points = stroke.get("points", [])
                if not isinstance(raw_points, list) or not raw_points:
                    continue
                coords = np.asarray(raw_points, dtype=np.float32)
                if coords.ndim != 2 or coords.shape[1] != 2 or not np.isfinite(coords).all() or np.any(coords < 0) or np.any(coords > 1):
                    continue
                coords[:, 0] *= (w - 1); coords[:, 1] *= (h - 1)
                coords = coords.astype(np.int32)
                radius = max(2, min(100, int(float(stroke.get("radius", 0.012)) * min(w, h))))
                color = 255 if stroke.get("tool") == "brush" else 0
                if len(coords) == 1:
                    cv2.circle(mask, tuple(coords[0]), radius, color, -1)
                else:
                    cv2.polylines(mask, [coords], False, color, radius * 2, lineType=cv2.LINE_AA)
                    for point in coords:
                        cv2.circle(mask, tuple(point), radius, color, -1)
        x, y, bw, bh = cv2.boundingRect(poly)
        if bw < 10 or bh < 10 or cv2.countNonZero(mask) < 100:
            continue
        surface_id = region.get("surface") if region.get("surface") in ("floor", "wall", "ceiling") else "floor"
        active = cv2.bitwise_and(mask, cv2.bitwise_not(protect_mask))
        # Материал ложится по перспективе плоскости и с освещением исходного фото (texture_preview.py)
        result = _apply_material_preview(result, active, protect_mask, poly, region["texture"], surface_id)
    ok, encoded = cv2.imencode('.jpg', result, [int(cv2.IMWRITE_JPEG_QUALITY), 94])
    if not ok:
        raise HTTPException(500, "Не удалось сформировать изображение.")
    return Response(content=encoded.tobytes(), media_type="image/jpeg", headers={"Cache-Control":"no-store"})


# --- Optional photorealistic AI inpainting (local SDXL; no paid API) ---
_AI_MODEL_ERROR = None
_AI_MODEL_ID = "diffusers/stable-diffusion-xl-1.0-inpainting-0.1"

@app.get("/visualize/ai-status")
def visualizer_ai_status():
    """Report free remote Kaggle worker or optional local AI configuration."""
    import os
    provider = os.getenv("SR_AI_PROVIDER", "local").strip().lower()
    if provider == "kaggle_gradio":
        worker_url = os.getenv("SR_KAGGLE_GRADIO_URL", "").strip()
        return {
            "feature": "free_kaggle_sdxl_inpainting",
            "provider": provider,
            "installed": bool(worker_url),
            "cuda_available": None,
            "gpu": "Kaggle GPU (availability depends on free quota)" if worker_url else None,
            "ready": bool(worker_url),
            "model": os.getenv("SR_INPAINT_MODEL", _AI_MODEL_ID),
            "note": "Бесплатный временный Kaggle worker. Пока ноутбук работает и ссылка активна; бесплатная GPU-квота ограничена. Платные сервисы не используются."
        }
    try:
        import torch
        has_torch = True
        cuda = bool(torch.cuda.is_available())
        gpu = torch.cuda.get_device_name(0) if cuda else None
    except Exception:
        has_torch, cuda, gpu = False, False, None
    try:
        import diffusers  # noqa: F401
        has_diffusers = True
    except Exception:
        has_diffusers = False
    return {
        "feature": "local_sdxl_inpainting",
        "installed": has_torch and has_diffusers,
        "cuda_available": cuda,
        "gpu": gpu,
        "ready": has_torch and has_diffusers and (cuda or os.getenv("SR_ALLOW_CPU_AI", "0") == "1"),
        "model": os.getenv("SR_INPAINT_MODEL", _AI_MODEL_ID),
        "note": "Веса модели загружаются при первом запросе; для SDXL рекомендуется NVIDIA GPU с достаточной VRAM."
    }

@app.post("/visualize/generate-realistic")
async def generate_realistic_visualization(
    file: UploadFile = File(...),
    regions: str = Form(...),
    protected: str = Form("[]"),
    prompt: str = Form(""),
    steps: int = Form(34),
    strength: float = Form(0.68),
):
    """Inpaint selected room surfaces, then composite only inside the approved mask.

    Pixels outside the editable mask (including protected polygons) are copied from
    the original photo exactly. This prevents model edits to windows/furniture only
    when their masks are correctly excluded/protected by the user or segmentation.
    """
    if cv2 is None:
        raise HTTPException(503, "OpenCV не установлен.")
    raw = await file.read(VISUALIZER_MAX_BYTES + 1)
    if len(raw) > VISUALIZER_MAX_BYTES:
        raise HTTPException(413, "Фото должно быть не больше 8 МБ.")
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR) if raw else None
    if image is None:
        raise HTTPException(415, "Не удалось прочитать фотографию.")
    h, w = image.shape[:2]
    if w * h > 4_000_000:
        scale = (4_000_000 / (w * h)) ** 0.5
        image = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        h, w = image.shape[:2]
    try:
        region_list = json.loads(regions)
        protected_list = json.loads(protected)
    except Exception as exc:
        raise HTTPException(422, "Маски поверхности или защищённых объектов некорректны.") from exc
    if not isinstance(region_list, list) or not 1 <= len(region_list) <= 3:
        raise HTTPException(422, "Выберите от одной до трёх поверхностей.")
    if not isinstance(protected_list, list) or len(protected_list) > 80:
        raise HTTPException(422, "Слишком много защищённых областей.")

    def polygon_mask(points, label):
        arr = np.asarray(points, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[1] != 2 or len(arr) < 3 or len(arr) > 100 or not np.isfinite(arr).all() or np.any(arr < 0) or np.any(arr > 1):
            raise HTTPException(422, f"Контур {label} некорректен.")
        arr[:, 0] *= (w - 1); arr[:, 1] *= (h - 1)
        mask = np.zeros((h, w), dtype=np.uint8)
        cv2.fillPoly(mask, [arr.astype(np.int32)], 255)
        return mask

    editable = np.zeros((h, w), dtype=np.uint8)
    for region in region_list:
        if not isinstance(region, dict) or region.get("surface") not in ("wall", "floor", "ceiling"):
            raise HTTPException(422, "Неизвестная поверхность.")
        mask = polygon_mask(region.get("points", []), region["surface"])
        for stroke in (region.get("strokes") or [])[:300]:
            if not isinstance(stroke, dict) or stroke.get("tool") not in ("brush", "eraser"):
                continue
            pts = np.asarray(stroke.get("points", []), dtype=np.float32)
            if pts.ndim != 2 or pts.shape[1] != 2 or not len(pts) or not np.isfinite(pts).all() or np.any(pts < 0) or np.any(pts > 1):
                continue
            pts[:, 0] *= (w - 1); pts[:, 1] *= (h - 1)
            pts = pts.astype(np.int32)
            radius = max(2, min(100, int(float(stroke.get("radius", .012)) * min(w, h))))
            color = 255 if stroke["tool"] == "brush" else 0
            if len(pts) == 1:
                cv2.circle(mask, tuple(pts[0]), radius, color, -1)
            else:
                cv2.polylines(mask, [pts], False, color, radius * 2, cv2.LINE_AA)
                for point in pts:
                    cv2.circle(mask, tuple(point), radius, color, -1)
        editable = cv2.bitwise_or(editable, mask)

    protected_mask = np.zeros((h, w), dtype=np.uint8)
    for poly in protected_list:
        protected_mask = cv2.bitwise_or(protected_mask, polygon_mask(poly, "защищённого объекта"))
    # Keep a small safety border around protected objects.
    protected_mask = cv2.dilate(protected_mask, np.ones((7, 7), np.uint8), iterations=1)
    overlap = cv2.countNonZero(cv2.bitwise_and(editable, protected_mask))
    editable = cv2.bitwise_and(editable, cv2.bitwise_not(protected_mask))
    editable_pixels = cv2.countNonZero(editable)
    if editable_pixels < max(150, int(h * w * .002)):
        raise HTTPException(422, "После исключения защищённых объектов не осталось достаточной области для изменения. Проверьте маску поверхности.")
    if overlap > max(100, int(cv2.countNonZero(editable) * .03)):
        # Not fatal: the protected polygon is subtracted, but make the correction visible.
        pass

    import os
    provider = os.getenv("SR_AI_PROVIDER", "local").strip().lower()
    pipe = None
    if provider == "kaggle_gradio":
        worker_url = os.getenv("SR_KAGGLE_GRADIO_URL", "").strip()
        if not worker_url:
            raise HTTPException(503, "Бесплатный Kaggle worker не подключён. Запустите Kaggle Notebook и задайте SR_KAGGLE_GRADIO_URL.")
    else:
        try:
            from ai_inpainting import get_pipeline
            pipe = get_pipeline()
        except Exception as exc:
            raise HTTPException(503, str(exc)) from exc

    from PIL import Image
    rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    # SDXL inpainting requires dimensions divisible by 8; cap longest edge at 1024.
    scale = min(1.0, 1024.0 / max(w, h))
    gen_w = max(64, int(round((w * scale) / 8) * 8))
    gen_h = max(64, int(round((h * scale) / 8) * 8))
    source_pil = Image.fromarray(rgb).resize((gen_w, gen_h), Image.Resampling.LANCZOS)
    mask_pil = Image.fromarray(editable).resize((gen_w, gen_h), Image.Resampling.NEAREST)
    # Material-specific instructions are essential: a generic prompt such as
    # "oak natural" is too vague and often produces a flat brown recolour.
    material_specs = {
        ("floor", "wood"): "natural light-to-medium oak engineered wood floor, realistic long individual floorboards, subtle oak grain, varied but restrained honey-beige tones, fine seams between planks, boards aligned with the room perspective, matte hardwax-oil finish, installed flooring, not a brown painted surface",
        ("floor", "wood-light"): "pale natural white-oak plank flooring, long individual boards, subtle fine oak grain, light warm beige and cream wood variation, narrow realistic joints, matte finish, perspective-aligned boards",
        ("floor", "wood-dark"): "natural smoked-oak wooden plank flooring, medium walnut-brown wood with visible authentic grain, individual long boards and fine seams, satin-matte finish, realistic perspective and scale",
        ("floor", "herringbone"): "premium natural oak parquet in a precise herringbone pattern, individual short rectangular wood blocks arranged at 90 degree angles, subtle oak grain, warm natural oak variation, realistic fine joints and matte finish",
        ("floor", "tile"): "realistic porcelain floor tiles, medium format square tiles, subtle stone texture, straight narrow grout joints, consistent tile scale and perspective, matte finish",
        ("floor", "tile-large"): "large-format warm light beige porcelain floor tiles, few straight narrow grout lines, subtle natural stone variation, realistic tile scale and room perspective, matte finish",
        ("floor", "marble"): "natural light marble floor slabs with restrained fine grey veining, realistic large slab scale, fine grout joints and polished stone finish",
        ("floor", "terrazzo"): "light terrazzo floor with small naturally distributed stone chips embedded in a warm ivory cement matrix, realistic fine aggregate and matte finish",
        ("wall", "paint-white"): "smooth professionally painted warm white interior wall, very subtle roller microtexture, even matte architectural paint, not glossy, no added objects",
        ("wall", "paint-beige"): "smooth warm greige-beige painted interior wall, subtle plaster microtexture, premium matte washable wall paint, even coverage",
        ("wall", "paint-sage"): "muted soft sage-green painted interior wall, subtle fine plaster texture, premium matte wall paint, calm desaturated natural colour",
        ("wall", "paint-blue"): "muted dusty blue-grey painted interior wall, fine plaster microtexture, premium matte finish, desaturated elegant colour",
        ("wall", "wallpaper"): "high quality subtle vertical stripe wallpaper, fine narrow elegant stripes, realistic paper surface and correctly scaled repeat pattern, neatly installed",
        ("wall", "wallpaper-floral"): "elegant understated small-scale botanical floral wallpaper, delicate repeating pattern, realistic printed paper texture, correct perspective and repeat scale",
        ("wall", "wallpaper-linen"): "premium warm neutral linen-texture wallpaper, fine woven textile-like grain, subtle natural beige variation, realistic wallpaper surface without oversized pattern",
        ("wall", "concrete"): "refined architectural microcement wall finish, subtle cloudy mineral variation, seamless smooth trowelled surface, matte natural grey-beige tone",
        ("wall", "brick"): "realistic thin decorative brick veneer wall, individual bricks with natural tonal variation, fine recessed mortar joints, consistent masonry scale",
        ("ceiling", "ceiling-white"): "smooth matte white finished ceiling, subtle fine plaster texture, clean professionally finished surface, preserve ceiling edges and all light fixtures",
        ("ceiling", "paint-white"): "smooth matte white ceiling paint, subtle plaster microtexture, even professional finish",
        ("ceiling", "paint-beige"): "very light warm ivory matte ceiling paint, subtle plaster microtexture, even professional finish",
    }
    material_lines = []
    for region in region_list:
        surface = str(region.get("surface"))
        texture = str(region.get("texture", ""))
        spec = material_specs.get((surface, texture))
        if spec:
            material_lines.append(f"For the {surface} surface only: {spec}.")
        else:
            material_lines.append(f"For the {surface} surface only, apply a realistic professional {texture} finish.")
    user_prompt = str(prompt or "").strip()[:500]
    user_instruction = f"Additional user preference: {user_prompt}." if user_prompt else ""
    full_prompt = (
        "Photorealistic renovation photograph of the SAME existing room, not a redesign. "
        "Replace the finish only inside the white editable mask. "
        + " ".join(material_lines) + " " + user_instruction + " "
        "The floor material must read as actual installed flooring with visible material structure, not a flat colour overlay. "
        "Respect the existing perspective, vanishing lines, surface boundaries, scale, and plane orientation. "
        "Keep every window, door, frame, skirting board outside the editable region, light fixture, radiator, furniture, decor, and room geometry exactly as in the source photograph. "
        "Do not add furniture, decoration, windows, doors, lights, patterns outside the selected surfaces, or architectural features. "
        "Professional real-estate interior photography, natural material detail, restrained realistic colours, high photographic fidelity."
    )
    negative = (
        "flat brown colour, solid colour floor, painted wood, no grain, giant wood grain, repeated obvious texture, "
        "floating planks, warped floorboards, incorrect perspective, random tiles, oversized grout, distorted wallpaper pattern, "
        "cartoon, illustration, CGI, 3d render, plastic texture, blurry, low resolution, warped architecture, "
        "extra window, extra door, changed furniture, duplicated objects, added furniture, text, watermark, oversaturated"
    )
    try:
        if provider == "kaggle_gradio":
            from gradio_client import Client
            client = Client(os.getenv("SR_KAGGLE_GRADIO_URL").strip())
            generated_path = client.predict(
                source_pil,
                mask_pil,
                full_prompt,
                negative,
                max(20, min(40, int(steps))),
                max(.50, min(.78, float(strength))),
                api_name="/inpaint",
            )
            generated = Image.open(generated_path).convert("RGB")
        else:
            import torch
            with torch.inference_mode():
                generated = pipe(
                    prompt=full_prompt,
                    negative_prompt=negative,
                    image=source_pil,
                    mask_image=mask_pil,
                    num_inference_steps=max(20, min(40, int(steps))),
                    strength=max(.50, min(.78, float(strength))),
                    guidance_scale=6.0,
                ).images[0]
    except Exception as exc:
        raise HTTPException(503, f"AI-генерация не завершилась: {type(exc).__name__}: {str(exc)[:180]}") from exc

    generated_rgb = np.asarray(generated.convert("RGB").resize((w, h), Image.Resampling.LANCZOS))
    generated_bgr = cv2.cvtColor(generated_rgb, cv2.COLOR_RGB2BGR)
    # Feather only the editable mask boundary; protected/unmasked pixels remain byte-identical.
    alpha = cv2.GaussianBlur(editable, (0, 0), sigmaX=2.0).astype(np.float32) / 255.0
    alpha[protected_mask > 0] = 0.0
    alpha = np.clip(alpha, 0, 1)[..., None]
    result = (generated_bgr.astype(np.float32) * alpha + image.astype(np.float32) * (1-alpha)).clip(0,255).astype(np.uint8)
    # Deterministic guard: all pixels outside the user-approved editable mask are preserved.
    untouched = (editable == 0) | (protected_mask > 0)
    result[untouched] = image[untouched]
    changed = np.any(result != image, axis=2)
    changed_ratio = float(changed[editable > 0].mean()) if editable_pixels else 0.0
    # A lightweight warning for common failure mode: a supposed wood/tile finish
    # that came back as a nearly featureless flat colour. This is a warning only;
    # the user still reviews the image because no generic metric proves realism.
    requested_materials = {str(r.get("texture", "")) for r in region_list}
    material_detail = "not-applicable"
    if requested_materials & {"wood", "wood-light", "wood-dark", "herringbone", "tile", "tile-large", "marble", "wallpaper", "wallpaper-floral", "wallpaper-linen"}:
        gray_generated = cv2.cvtColor(generated_bgr, cv2.COLOR_BGR2GRAY)
        active_gray = gray_generated[editable > 0]
        detail_score = float(cv2.Laplacian(gray_generated, cv2.CV_32F).var()) if active_gray.size else 0.0
        material_detail = "low-detail" if detail_score < 18.0 else "visible-detail"
    ok, encoded = cv2.imencode(".png", result, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    if not ok:
        raise HTTPException(500, "Не удалось сохранить результат генерации.")
    return Response(content=encoded.tobytes(), media_type="image/png", headers={
        "Cache-Control": "no-store",
        "X-SR-Quality-Guard": "unmasked-and-protected-pixels-preserved",
        "X-SR-Changed-Ratio": f"{changed_ratio:.3f}",
        "X-SR-Review-Required": "true",
        "X-SR-Material-Conditioning": "surface-and-material-specific",
        "X-SR-Material-Detail": material_detail,
    })
