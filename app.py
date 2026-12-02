from dataclasses import asdict
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from flask import (
    Flask,
    Response,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf

from config import Config
import database as db
from domain.events import DataClearedEvent, ProgressResetEvent
from domain.models import DailyNewLimitReached
from domain.study_service import AppContainer, create_app_container
from forms import (
    CardForm,
    DeckForm,
    EditDeckForm,
    EmptyForm,
    ExamForm,
    ExamImportForm,
    FolderForm,
    ImportForm,
)

# 設定日誌
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

_CSP_POLICY = (
    "default-src 'self'; img-src 'self' data:; "
    "style-src 'self'; script-src 'self'; font-src 'self'"
)


def create_app(db_path: str | None = None, webhook_url: str | None = None) -> Flask:
    flask_app = Flask(__name__)
    flask_app.config.from_object(Config)
    CSRFProtect(flask_app)
    if db_path is not None:
        flask_app.extensions["container"] = create_app_container(
            db_path, webhook_url or ""
        )
    return flask_app


app = create_app()


def _get_container() -> AppContainer:
    container = current_app.extensions.get("container")
    if container is not None:
        return container
    return db.get_container()


def _get_daily_new_limit(c: AppContainer) -> int:
    raw = c.settings_repo.get("daily_new_limit", "0")
    try:
        return max(0, int(raw or "0"))
    except (TypeError, ValueError):
        return 0


def _compute_asset_version() -> str:
    static_dir = Path(__file__).resolve().parent / "static"
    try:
        mtimes = [p.stat().st_mtime for p in static_dir.rglob("*") if p.is_file()]
        if mtimes:
            return str(int(max(mtimes)))
    except OSError:
        pass
    return "1"


ASSET_VERSION = _compute_asset_version()


def is_safe_url(target):
    if not isinstance(target, str) or not target:
        return False
    if "\\" in target or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    if (
        test_url.username is not None
        or test_url.password is not None
        or "@" in test_url.netloc
    ):
        return False
    return test_url.scheme in ("http", "https") and ref_url.netloc == test_url.netloc


def _flash_form_errors(form, prefix: str) -> None:
    for _field, errors in form.errors.items():
        for error in errors:
            flash(f"{prefix}: {error}", "danger")


def _is_submitted_from_index() -> bool:
    if request.form.get("source") == "index":
        return True
    ref = request.referrer
    return bool(ref and is_safe_url(ref) and urlparse(ref).path == url_for("index"))


_MAX_REVIEW_DURATION_MS = 600_000


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", _CSP_POLICY)
    if (
        request.path.startswith("/study/api/")
        or request.path == "/settings/export-revlog"
    ):
        response.headers["Cache-Control"] = "no-store"
    elif response.mimetype == "text/html":
        response.headers.setdefault("Cache-Control", "no-cache, private")
    return response


@app.route("/health")
def health_check():
    try:
        _get_container().adapter.execute("SELECT 1")
        return jsonify({"status": "ok"}), 200
    except Exception:
        logger.exception("Health check failed")
        return jsonify({"status": "error"}), 503


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    logger.warning(
        "CSRF 驗證失敗 - IP: %s, URL: %s, Method: %s, Referrer: %s",
        request.remote_addr,
        request.url,
        request.method,
        request.referrer,
    )
    if request.path.startswith("/study/api/"):
        return jsonify({"error": "CSRF validation failed"}), 400
    flash("CSRF 驗證失敗，請重試或重新整理頁面。", "danger")
    ref = request.referrer
    if ref and is_safe_url(ref):
        return redirect(ref)
    return redirect(url_for("index"))


@app.context_processor
def inject_template_globals():
    return dict(empty_form=EmptyForm(), asset_version=ASSET_VERSION)


def _render_index_page(
    folder_form=None,
    deck_form=None,
    card_form=None,
    import_form=None,
    active_modal=None,
):
    db.process_expired_exams()
    folders, unassigned_decks = db.get_folders_with_decks()

    decks_map = {d["id"]: d for f in folders for d in f["decks"]}
    for d in unassigned_decks:
        decks_map.setdefault(d["id"], d)
    deck_choices = [(did, decks_map[did]["name"]) for did in sorted(decks_map)]
    folder_choices = [(f["id"], f["name"]) for f in folders]

    if folder_form is None:
        folder_form = FolderForm(formdata=None)
    if deck_form is None:
        deck_form = DeckForm(formdata=None)
    deck_form.folders.choices = folder_choices

    if card_form is None:
        card_form = CardForm(formdata=None)
    card_form.decks.choices = deck_choices

    if import_form is None:
        import_form = ImportForm(formdata=None)
    import_form.decks.choices = deck_choices

    upcoming_exams = db.get_all_exams(active_only=True)
    today_stats = db.get_today_summary_stats()

    return render_template(
        "index.html",
        folders=folders,
        unassigned_decks=unassigned_decks,
        folder_form=folder_form,
        deck_form=deck_form,
        card_form=card_form,
        import_form=import_form,
        upcoming_exams=upcoming_exams,
        today_stats=today_stats,
        active_modal=active_modal,
    )


@app.route("/")
def index():
    return _render_index_page()


# Folders and Decks Routing


@app.route("/folders/add", methods=["POST"])
def add_folder():
    c = _get_container()
    form = FolderForm()
    if form.validate_on_submit():
        try:
            c.folder_deck_repo.create_folder(form.name.data)
            flash("資料夾建立成功！", "success")
            return redirect(url_for("index"))
        except ValueError as e:
            form.name.errors.append(str(e))
            flash(f"資料夾建立失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "資料夾建立失敗")

    return _render_index_page(folder_form=form, active_modal="add-folder-modal")


@app.route("/folders/delete/<int:folder_id>", methods=["POST"])
def delete_folder(folder_id):
    form = EmptyForm()
    if form.validate_on_submit():
        _get_container().folder_deck_repo.delete_folder(folder_id)
        flash("資料夾已刪除！", "warning")
    else:
        flash("刪除失敗：CSRF 憑證無效或已過期，請重新整理頁面再試。", "danger")
    return redirect(url_for("index"))


@app.route("/decks/add", methods=["POST"])
def add_deck():
    c = _get_container()
    folders_all = [asdict(f) for f in c.folder_deck_repo.list_all_folders()]
    form = DeckForm()
    form.folders.choices = [(f["id"], f["name"]) for f in folders_all]

    if form.validate_on_submit():
        try:
            c.folder_deck_repo.create_deck(form.name.data, form.folders.data)
            flash("牌組建立成功！", "success")
            return redirect(url_for("index"))
        except ValueError as e:
            form.name.errors.append(str(e))
            flash(f"牌組建立失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "牌組建立失敗")

    return _render_index_page(deck_form=form, active_modal="add-deck-modal")


@app.route("/decks/edit/<int:deck_id>", methods=["GET", "POST"])
def edit_deck(deck_id):
    deck = db.get_deck_by_id(deck_id)
    if not deck:
        flash("找不到該牌組！", "danger")
        return redirect(url_for("index"))

    folders_all = db.get_all_folders()
    form = EditDeckForm()
    form.folders.choices = [(f["id"], f["name"]) for f in folders_all]

    if request.method == "POST":
        if form.validate_on_submit():
            try:
                db.update_deck(
                    deck_id,
                    form.name.data,
                    form.folders.data,
                    card_type=form.card_type.data or None,
                )
                flash("牌組更新成功！", "success")
                return redirect(url_for("index"))
            except ValueError as e:
                flash(f"牌組更新失敗: {str(e)}", "danger")
    else:
        form.name.data = deck["name"]
        form.folders.data = db.get_deck_folders(deck_id)

    return render_template("edit_deck.html", form=form, deck=deck)


@app.route("/decks/delete/<int:deck_id>", methods=["POST"])
def delete_deck(deck_id):
    form = EmptyForm()
    if form.validate_on_submit():
        db.delete_deck(deck_id)
        flash("牌組已刪除！", "warning")
    else:
        flash("刪除失敗：CSRF 憑證無效或已過期，請重新整理頁面再試。", "danger")
    return redirect(url_for("index"))


# Cards Routing


CARDS_PAGE_SIZE = 50


def _cards_list_redirect_url():
    next_url = request.form.get("next") or request.args.get("next")
    if next_url and is_safe_url(next_url):
        return next_url

    ref = request.referrer
    if ref and is_safe_url(ref):
        ref_parsed = urlparse(ref)
        if ref_parsed.path == url_for("cards_list"):
            return ref

    params: dict[str, Any] = {}
    search = request.values.get("search")
    page = request.values.get("page", type=int)
    deck_id = request.values.get("deck_id", type=int)
    if search:
        params["search"] = search
    if page and page > 1:
        params["page"] = page
    if deck_id:
        params["deck_id"] = deck_id
    return url_for("cards_list", **params)


def _render_cards_page(card_form=None, import_form=None, active_modal=None):
    search = request.args.get("search", "")
    page = max(1, request.args.get("page", 1, type=int))
    deck_id = request.args.get("deck_id", None, type=int)
    decks_all = db.get_all_decks()
    choices = [(d["id"], d["name"]) for d in decks_all]
    if card_form is None:
        card_form = CardForm(formdata=None)
        card_form.decks.data = [deck_id] if deck_id else []
    if import_form is None:
        import_form = ImportForm(formdata=None)
        import_form.decks.data = [deck_id] if deck_id else []
    card_form.decks.choices = choices
    import_form.decks.choices = choices
    cards, total = db.get_all_cards_paged(search, page, CARDS_PAGE_SIZE, deck_id)
    return render_template(
        "cards.html",
        cards=cards,
        total=total,
        search=search,
        page=page,
        total_pages=(total + CARDS_PAGE_SIZE - 1) // CARDS_PAGE_SIZE,
        card_form=card_form,
        import_form=import_form,
        deck_id=deck_id,
        current_deck=next((d for d in decks_all if d["id"] == deck_id), None),
        active_modal=active_modal,
    )


@app.route("/cards")
def cards_list():
    return _render_cards_page()


@app.route("/cards/add", methods=["POST"])
def add_card():
    decks_all = db.get_all_decks()
    form = CardForm()
    form.decks.choices = [(d["id"], d["name"]) for d in decks_all]

    if form.validate_on_submit():
        try:
            _card_id, merged = db.add_card(
                form.front.data, form.back.data, form.card_type.data, form.decks.data
            )
            if merged:
                flash("單字已存在，釋義合併成功！", "info")
            else:
                flash("單字卡建立成功！", "success")
            referrer = request.referrer
            if referrer and is_safe_url(referrer):
                return redirect(referrer)
            if request.form.get("source") == "index":
                return redirect(url_for("index"))
            return redirect(url_for("cards_list"))
        except ValueError as e:
            flash(f"建立失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "建立失敗")

    if _is_submitted_from_index():
        return _render_index_page(card_form=form, active_modal="add-card-modal")
    return _render_cards_page(card_form=form, active_modal="add-card-modal")


@app.route("/cards/edit/<int:card_id>", methods=["GET", "POST"])
def edit_card(card_id):
    card = db.get_card_by_id(card_id)
    if not card:
        flash("找不到該記憶卡！", "danger")
        return redirect(_cards_list_redirect_url())

    decks_all = db.get_all_decks()
    form = CardForm()
    form.decks.choices = [(d["id"], d["name"]) for d in decks_all]

    if request.method == "POST":
        if form.validate_on_submit():
            try:
                db.update_card(
                    card_id,
                    form.front.data,
                    form.back.data,
                    form.card_type.data,
                    form.decks.data,
                )
                flash("單字卡更新成功！", "success")
                return redirect(_cards_list_redirect_url())
            except ValueError as e:
                flash(f"單字卡更新失敗: {str(e)}", "danger")
    else:
        form.front.data = card["front"]
        form.back.data = card["back"]
        form.card_type.data = card["card_type"]
        form.decks.data = card["deck_ids"]

    return render_template("edit_card.html", form=form, card=card)


@app.route("/cards/delete/<int:card_id>", methods=["POST"])
def delete_card(card_id):
    form = EmptyForm()
    if form.validate_on_submit():
        db.delete_card(card_id)
        flash("記憶卡已刪除！", "warning")
    else:
        flash("刪除失敗：CSRF 憑證無效或已過期，請重新整理頁面再試。", "danger")
    return redirect(_cards_list_redirect_url())


@app.route("/cards/import", methods=["POST"])
def import_csv():
    decks_all = db.get_all_decks()
    form = ImportForm()
    form.decks.choices = [(d["id"], d["name"]) for d in decks_all]

    if form.validate_on_submit():
        try:
            imported, merged = db.import_csv_data(
                form.csv_text.data, form.decks.data, form.card_type.data
            )
            flash(f"匯入完成！新增: {imported} 筆，合併重複: {merged} 筆。", "success")
            referrer = request.referrer
            if referrer and is_safe_url(referrer):
                return redirect(referrer)
            if request.form.get("source") == "index":
                return redirect(url_for("index"))
            return redirect(url_for("cards_list"))
        except ValueError as e:
            flash(f"匯入失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "匯入失敗")

    if _is_submitted_from_index():
        return _render_index_page(import_form=form, active_modal="import-cards-modal")
    return _render_cards_page(import_form=form, active_modal="import-cards-modal")


# Study Routing


@app.route("/study/deck/<int:deck_id>")
def study_deck(deck_id):
    deck = db.get_deck_by_id(deck_id)
    if not deck:
        flash("找不到該牌組！", "danger")
        return redirect(url_for("index"))
    return render_template(
        "study.html", mode_type="deck", mode_id=deck_id, title=deck["name"]
    )


@app.route("/study/folder/<int:folder_id>")
def study_folder(folder_id):
    folder = db.get_folder_by_id(folder_id)
    if not folder:
        flash("找不到該資料夾！", "danger")
        return redirect(url_for("index"))
    return render_template(
        "study.html", mode_type="folder", mode_id=folder_id, title=folder["name"]
    )


@app.route("/study/exam/<int:exam_id>")
def study_exam(exam_id):
    exam = db.get_exam_by_id(exam_id)
    if not exam:
        flash("找不到該考試行程！", "danger")
        return redirect(url_for("index"))
    return render_template(
        "study.html",
        mode_type="exam",
        mode_id=exam_id,
        title=f"考試準備: {exam['name']}",
    )


@app.route("/study/today/exams")
def study_today_exams():
    return render_template(
        "study.html", mode_type="today_exams", mode_id=0, title="今日考試單字"
    )


@app.route("/study/today/general")
def study_today_general():
    return render_template(
        "study.html", mode_type="today_general", mode_id=0, title="今日一般複習"
    )


# Study APIs


@app.route("/study/api/cards")
def get_study_cards_api():
    try:
        db.process_expired_exams()
        mode_type = request.args.get("type")
        mode_id = request.args.get("id", type=int)

        if mode_type in ("deck", "folder", "exam") and (
            mode_id is None or mode_id <= 0
        ):
            return jsonify({"error": "Invalid id"}), 400

        if mode_type == "deck":
            result = db.get_study_cards(deck_id=mode_id)
        elif mode_type == "folder":
            result = db.get_study_cards(folder_id=mode_id)
        elif mode_type == "exam":
            result = db.get_study_cards(exam_id=mode_id)
        elif mode_type == "today_exams":
            result = db.get_today_cards(only_exams=True)
        elif mode_type == "today_general":
            result = db.get_today_cards(only_exams=False)
        else:
            return jsonify({"error": "Invalid type"}), 400

        return jsonify(
            {
                "new_cards": result.new_cards,
                "due_cards": result.due_cards,
                "next_due_at": getattr(result, "next_due_at", None),
            }
        )
    except Exception:
        logger.exception("讀取學習卡片時發生未預期錯誤")
        return jsonify({"error": "Internal server error"}), 500


@app.route("/study/api/csrf-token")
def get_csrf_token_api():
    return jsonify({"csrf_token": generate_csrf()}), 200


@app.route("/study/api/review", methods=["POST"])
def review_card_api():
    data = request.get_json(silent=True)
    if not data or "card_id" not in data or "rating" not in data:
        return jsonify({"error": "Missing parameters"}), 400

    raw_card_id = data["card_id"]
    raw_rating = data["rating"]
    if isinstance(raw_card_id, bool) or isinstance(raw_rating, bool):
        return jsonify({"error": "Invalid parameters"}), 400

    try:
        card_id = int(raw_card_id)
        rating = int(raw_rating)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid parameters"}), 400

    if card_id <= 0:
        return jsonify({"error": "Invalid card_id"}), 400

    request_id = data.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 64
    ):
        return jsonify({"error": "Invalid request_id"}), 400

    if rating not in [1, 2, 3, 4]:
        return jsonify({"error": "Invalid rating"}), 400

    has_duration = "duration" in data or "review_duration" in data
    raw_duration = (
        data["duration"] if "duration" in data else data.get("review_duration")
    )
    duration_ms: int | None = None
    if has_duration and raw_duration is not None:
        if isinstance(raw_duration, bool):
            return jsonify({"error": "Invalid duration"}), 400
        try:
            duration_ms = int(raw_duration)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid duration"}), 400
        if duration_ms < 0:
            return jsonify({"error": "Invalid duration"}), 400
        duration_ms = min(duration_ms, _MAX_REVIEW_DURATION_MS)

    try:
        study_service = _get_container().study_service
        if duration_ms is not None:
            next_review = study_service.submit_card_review(
                card_id, rating, request_id.strip(), duration=duration_ms
            )
        else:
            next_review = study_service.submit_card_review(
                card_id, rating, request_id.strip()
            )
    except DailyNewLimitReached as error:
        return jsonify({"error": str(error)}), 409
    except ValueError as error:
        msg = str(error)
        if "Card not found" in msg:
            return jsonify({"error": "Card not found"}), 404
        if "request_id" in msg:
            return jsonify({"error": msg}), 409
        return jsonify({"error": msg}), 400
    except Exception:
        logger.exception("處理複習請求時發生未預期錯誤 (card_id=%s)", card_id)
        return jsonify({"error": "Internal server error"}), 500

    if not next_review:
        return jsonify({"error": "Card not found"}), 404

    return jsonify({"status": "success", "next_review": next_review})


# Settings Routing


def _render_settings_page(
    c: AppContainer,
    *,
    desired_retention: float | None = None,
    fsrs_weights: str | None = None,
    daily_new_limit: int | str | None = None,
):
    if desired_retention is None:
        retention_val = c.settings_repo.get("desired_retention", "0.9")
        try:
            desired_retention = float(retention_val or "0.9")
        except (ValueError, TypeError):
            desired_retention = 0.9

    if fsrs_weights is None:
        fsrs_weights = c.settings_repo.get("fsrs_weights", "") or ""
        if fsrs_weights == "預設 (尚未最佳化)":
            fsrs_weights = ""

    if daily_new_limit is None:
        daily_new_limit = _get_daily_new_limit(c)

    return render_template(
        "settings.html",
        desired_retention=desired_retention,
        fsrs_weights=fsrs_weights,
        daily_new_limit=daily_new_limit,
    )


@app.route("/settings", methods=["GET", "POST"])
def settings():
    c = _get_container()
    if request.method == "POST":
        form = EmptyForm()
        if form.validate_on_submit():
            desired_retention = request.form.get("desired_retention", "")
            try:
                val = float(desired_retention)
                if 0.7 <= val <= 0.99:
                    c.settings_repo.set("desired_retention", str(val))
                    flash(
                        f"設定已更新！FSRS 記憶程度（期望保留率）已設為 {int(val * 100)}%",
                        "success",
                    )
                else:
                    flash("無效的記憶程度數值，範圍應在 0.70 到 0.99 之間", "danger")
            except (ValueError, TypeError):
                flash("無效的數值格式", "danger")
        else:
            flash("CSRF 驗證失敗，請重試。", "danger")
        return redirect(url_for("settings"))

    return _render_settings_page(c)


@app.route("/settings/export-revlog")
def export_revlog():
    c = _get_container()
    return Response(
        stream_with_context(c.study_service.stream_revlog_csv()),
        mimetype="text/csv",
        headers={"Content-disposition": "attachment; filename=revlog.csv"},
    )


@app.route("/settings/update-weights", methods=["POST"])
def update_weights():
    c = _get_container()
    form = EmptyForm()
    if form.validate_on_submit():
        weights = (request.form.get("fsrs_weights") or "").strip()
        if not weights or weights == "預設 (尚未最佳化)":
            c.settings_repo.set("fsrs_weights", "")
            flash("已恢復為 FSRS 預設參數！", "success")
            return redirect(url_for("settings"))
        try:
            w_list = [float(x.strip()) for x in weights.split(",")]
            if len(w_list) == 21:
                c.fsrc_scheduler.validate_parameters(tuple(w_list))
                c.settings_repo.set("fsrs_weights", weights)
                flash("FSRS 參數已更新！", "success")
                return redirect(url_for("settings"))
            flash(
                f"參數數量不正確 ({len(w_list)})。目前版本需要 21 個數值。",
                "danger",
            )
            return _render_settings_page(c, fsrs_weights=weights)
        except ValueError as e:
            flash(f"參數無效：{str(e)}", "danger")
            return _render_settings_page(c, fsrs_weights=weights)
    else:
        flash("CSRF 驗證失敗", "danger")
    return redirect(url_for("settings"))


@app.route("/settings/daily-new-limit", methods=["POST"])
def update_daily_new_limit():
    c = _get_container()
    form = EmptyForm()
    if form.validate_on_submit():
        raw_val = request.form.get("daily_new_limit", "").strip()
        if not raw_val or raw_val == "0":
            c.settings_repo.set("daily_new_limit", "0")
            flash("每日新卡上限已取消（不限制數量）。", "success")
            return redirect(url_for("settings"))
        try:
            limit = int(raw_val)
            if 0 <= limit <= 10000:
                c.settings_repo.set("daily_new_limit", str(limit))
                flash(f"每日新卡上限已設為 {limit} 張。", "success")
                return redirect(url_for("settings"))
            flash("每日新卡上限必須介於 0 到 10000（0 代表不限制）。", "danger")
            return _render_settings_page(c, daily_new_limit=raw_val)
        except (TypeError, ValueError):
            flash("每日新卡上限必須是整數。", "danger")
            return _render_settings_page(c, daily_new_limit=raw_val)
    else:
        flash("CSRF 驗證失敗", "danger")
    return redirect(url_for("settings"))


@app.route("/settings/reset-progress", methods=["POST"])
def reset_progress():
    c = _get_container()
    form = EmptyForm()
    if form.validate_on_submit():
        c.card_repo.reset_all_progress()
        c.notifier.notify(ProgressResetEvent())
        flash("已成功重置所有記憶卡的學習進度！", "success")
    else:
        flash("CSRF 驗證失敗，請重試。", "danger")
    return redirect(url_for("settings"))


@app.route("/settings/clear-data", methods=["POST"])
def clear_data():
    c = _get_container()
    form = EmptyForm()
    if form.validate_on_submit():
        c.settings_repo.clear_all_data()
        c.notifier.notify(DataClearedEvent())
        flash("已清空所有記憶卡、牌組與資料夾資料！", "danger")
    else:
        flash("CSRF 驗證失敗，請重試。", "danger")
    return redirect(url_for("index"))


# Exam Routes


def _render_exams_page(
    exam_form=None, import_form=None, active_exam_tab: str = "manual"
):
    db.process_expired_exams()
    exams = db.get_all_exams()

    if exam_form is None:
        folders = db.get_all_folders()
        decks = db.get_all_decks()
        exam_form = ExamForm(formdata=None)
        exam_form.decks.choices = [(d["id"], d["name"]) for d in decks]
        exam_form.folders.choices = [(f["id"], f["name"]) for f in folders]
    if import_form is None:
        import_form = ExamImportForm(formdata=None)

    return render_template(
        "exams.html",
        exams=exams,
        form=exam_form,
        import_form=import_form,
        active_exam_tab=active_exam_tab,
    )


@app.route("/exams")
def exams_list():
    return _render_exams_page()


@app.route("/exams/add", methods=["POST"])
def add_exam():
    folders = db.get_all_folders()
    decks = db.get_all_decks()

    form = ExamForm()
    form.decks.choices = [(d["id"], d["name"]) for d in decks]
    form.folders.choices = [(f["id"], f["name"]) for f in folders]

    if form.validate_on_submit():
        if not form.decks.data and not form.folders.data:
            flash("建立失敗：必須至少選擇一個牌組或資料夾作為考試範圍！", "danger")
        else:
            try:
                db.create_exam(
                    form.name.data, form.date.data, form.decks.data, form.folders.data
                )
                flash("考試行程建立成功，單字排程已自動調配！", "success")
                return redirect(url_for("exams_list"))
            except ValueError as e:
                flash(f"建立失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "建立失敗")

    return _render_exams_page(exam_form=form, active_exam_tab="manual")


@app.route("/exams/import", methods=["POST"])
def import_exams():
    form = ExamImportForm()
    if form.validate_on_submit():
        try:
            imported, skipped = db.import_exams_csv_detailed(form.csv_text.data)
            if imported > 0:
                flash(
                    f"成功匯入 {imported} 筆考試行程！相關單字排程已重新配置。",
                    "success",
                )
                if skipped:
                    flash(
                        f"已略過 {len(skipped)} 行無效或找不到對象的資料：{skipped[0]}",
                        "warning",
                    )
                return redirect(url_for("exams_list"))
            else:
                detail = f"（{skipped[0]}）" if skipped else ""
                flash(
                    f"匯入失敗：沒有可匯入的有效考試行程，請檢查格式或名稱是否正確{detail}。",
                    "danger",
                )
        except ValueError as e:
            flash(f"匯入失敗: {str(e)}", "danger")
    else:
        _flash_form_errors(form, "匯入失敗")

    return _render_exams_page(import_form=form, active_exam_tab="import")


@app.route("/exams/delete/<int:exam_id>", methods=["POST"])
def delete_exam(exam_id):
    form = EmptyForm()
    if form.validate_on_submit():
        db.delete_exam(exam_id)
        flash("考試行程已刪除！", "warning")
    else:
        flash("刪除失敗：CSRF 憑證無效或已過期，請重新整理頁面再試。", "danger")
    return redirect(url_for("exams_list"))


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "False").lower() in ("true", "1")
    # Intentional LAN/Pi dev entrypoint binding on all interfaces.
    app.run(host="0.0.0.0", port=10000, debug=debug_mode)  # nosec B104
