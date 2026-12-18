# 提供书目搜索和详情页面，并限制只有馆员可以维护书目和馆藏副本。
"""Catalogue Management: list, title detail, and inventory."""

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.blueprints.auth import librarian_required, login_required
from app.db import connect
from app.security import csrf_is_valid, reject_csrf
from app.services import catalogue_queries as queries, reservation_allocation

catalogue_bp = Blueprint("catalogue", __name__)

CATALOGUE_PAGE_SIZE = 12
_SEARCH_FIELDS = ("all", "title", "author", "isbn")


# 返回 catalogue 服务（数据库连接 + 查询模块），供路由调用。
def load_catalogue():
    return {"connect": connect, "queries": queries}


# 返回预约模块服务，用于跨模块分配副本。
def load_reservations():
    return {"allocation": reservation_allocation}


# 渲染 catalogue 未接入时的占位页。
def _placeholder(heading, detail):
    return render_template(
        "placeholder.html",
        heading=heading,
        module="Catalogue Management",
        detail=detail,
    )


# 副本变为可借时，把它分配给排队中的下一位读者。
def _allocate_if_available(cursor, copy_id, status):
    if status != "available":
        return
    reservations = load_reservations()
    if reservations is not None:
        reservations["allocation"].allocate_available_copy(cursor, copy_id)


# 只保留非默认的筛选参数，让分页链接更简洁。
def _filter_args(q, field, category, available_only):
    args = {}
    if q:
        args["q"] = q
    if field and field != "all":
        args["field"] = field
    if category:
        args["category"] = category
    if available_only:
        args["available"] = "1"
    return args


# 生成保留当前搜索和筛选条件的分页链接。
def _page_link(page, q, field, category, available_only):
    args = _filter_args(q, field, category, available_only)
    if page and page != 1:
        args["page"] = page
    return url_for("catalogue.index", **args)


# 目录页：处理搜索、筛选和分页。
# 读者和馆员登录后都能查书。
@catalogue_bp.get("/catalogue")
@login_required
def index():
    catalogue = load_catalogue()
    if catalogue is None:
        return _placeholder(
            "Catalogue",
            "Search, filters, pagination, titles and copies go here. "
            "This page fills in when the catalogue package is in the working tree.",
        )

    q = request.args.get("q", "").strip()
    field = request.args.get("field", "all").strip().lower()
    if field not in _SEARCH_FIELDS:
        field = "all"
    category = request.args.get("category", "").strip()
    available_only = request.args.get("available", "").strip() in (
        "1", "true", "yes", "on",
    )

    page = request.args.get("page", 1, type=int)
    if not page or page < 1:
        page = 1

    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            categories = catalogue["queries"].get_categories(cursor)
            total = catalogue["queries"].count_titles_matching(
                cursor, q=q, field=field, category=category,
                available_only=available_only,
            )
            total_pages = (total + CATALOGUE_PAGE_SIZE - 1) // CATALOGUE_PAGE_SIZE
            if total_pages < 1:
                total_pages = 1
            page = min(page, total_pages)
            offset = (page - 1) * CATALOGUE_PAGE_SIZE
            titles = catalogue["queries"].search_titles(
                cursor, q=q, field=field, category=category,
                available_only=available_only,
                limit=CATALOGUE_PAGE_SIZE, offset=offset,
            )
    except Exception as exc:
        return _placeholder("Catalogue", f"Catalogue is connected, but the database is not ready: {exc}")

    pagination = {
        "prev_url": _page_link(page - 1, q, field, category, available_only)
        if page > 1 else None,
        "next_url": _page_link(page + 1, q, field, category, available_only)
        if page < total_pages else None,
        "pages": [
            {
                "number": p,
                "url": _page_link(p, q, field, category, available_only),
                "current": p == page,
            }
            for p in range(1, total_pages + 1)
        ],
    }

    return render_template(
        "catalogue/index.html",
        titles=titles,
        total=total,
        page=page,
        per_page=CATALOGUE_PAGE_SIZE,
        total_pages=total_pages,
        q=q,
        field=field,
        category=category,
        categories=categories,
        available_only=available_only,
        pagination=pagination,
    )


# 书籍详情页：返回一本书的信息和它的实体副本。
@catalogue_bp.get("/title/<int:title_id>")
@login_required
def title_detail(title_id):
    catalogue = load_catalogue()
    if catalogue is None:
        return _placeholder(
            f"Title {title_id}",
            "Book details and per-copy status go here.",
        )
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            title = catalogue["queries"].get_title(cursor, title_id)
            copies = catalogue["queries"].get_copies_for_title(cursor, title_id)
    except Exception as exc:
        return _placeholder(f"Title {title_id}", f"Catalogue is connected, but the database is not ready: {exc}")
    status = 404 if title is None else 200
    return render_template("catalogue/title.html", title=title, copies=copies), status


# 渲染库存页，含标题列表和副本表单状态。
def _render_inventory(catalogue, error=None, copy_form=None):
    titles, categories = [], []
    load_error = None
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            titles = catalogue["queries"].get_all_titles(cursor)
            categories = catalogue["queries"].get_categories(cursor)
    except Exception as exc:
        load_error = str(exc)
    form = copy_form or {}
    return render_template(
        "catalogue/inventory.html",
        titles=titles,
        categories=categories,
        error=error or load_error,
        copy_title=form.get("title", ""),
        copy_barcode=form.get("barcode", ""),
        copy_status=form.get("status", "available"),
        copy_location=form.get("location", ""),
    )


# 仅馆员可访问的库存管理页。
# 库存操作还要检查馆员身份，读者直接访问网址也无法进入。
@catalogue_bp.get("/inventory")
@librarian_required
def inventory():
    catalogue = load_catalogue()
    if catalogue is None:
        return _placeholder(
            "Inventory",
            "Librarian add/edit title and copy tools go here.",
        )
    return _render_inventory(catalogue)


# 渲染编辑已有书名用的表单页。
@catalogue_bp.get("/titles/<int:title_id>/edit")
@librarian_required
def edit_title(title_id):
    catalogue = load_catalogue()
    if catalogue is None:
        return _placeholder("Edit title", "Title editing tools go here.")
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            title = catalogue["queries"].get_title(cursor, title_id)
            categories = catalogue["queries"].get_categories(cursor)
    except Exception as exc:
        return _placeholder("Edit title", f"Could not load the title: {exc}")
    if title is None:
        flash("That title does not exist.")
        return redirect(url_for("catalogue.inventory"))
    return render_template(
        "catalogue/title_edit.html", title=title, categories=categories
    )


# 处理新增一本书的表单提交（仅馆员）。
@catalogue_bp.post("/titles")
@librarian_required
def create_title():
    if not csrf_is_valid():
        return reject_csrf()
    catalogue = load_catalogue()
    if catalogue is None:
        flash("Adding a title is not implemented yet.")
        return redirect(url_for("catalogue.inventory"))
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            catalogue["queries"].create_title(
                cursor,
                isbn=request.form.get("isbn", ""),
                title=request.form.get("title", ""),
                author=request.form.get("author", ""),
                category=request.form.get("category", ""),
                description=request.form.get("description", ""),
                has_digital_version=request.form.get("has_digital_version") == "1",
                cover_url=request.form.get("cover_url", ""),
            )
            connection.commit()
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("catalogue.inventory"))
    flash("Title added.")
    return redirect(url_for("catalogue.inventory"))


# 处理编辑已有书名的表单提交（仅馆员）。
@catalogue_bp.post("/titles/<int:title_id>")
@librarian_required
def update_title(title_id):
    if not csrf_is_valid():
        return reject_csrf()
    catalogue = load_catalogue()
    if catalogue is None:
        flash("Editing a title is not implemented yet.")
        return redirect(url_for("catalogue.inventory"))
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            catalogue["queries"].update_title(
                cursor,
                title_id,
                isbn=request.form.get("isbn", ""),
                title=request.form.get("title", ""),
                author=request.form.get("author", ""),
                category=request.form.get("category", ""),
                description=request.form.get("description", ""),
                has_digital_version=request.form.get("has_digital_version") == "1",
                cover_url=request.form.get("cover_url", ""),
            )
            connection.commit()
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("catalogue.edit_title", title_id=title_id))
    flash("Title updated.")
    return redirect(url_for("catalogue.title_detail", title_id=title_id))


# 处理注册一个实体副本的表单提交（仅馆员）。
@catalogue_bp.post("/copies")
@librarian_required
def create_copy():
    if not csrf_is_valid():
        return reject_csrf()
    catalogue = load_catalogue()
    if catalogue is None:
        flash("Registering a copy is not implemented yet.")
        return redirect(url_for("catalogue.inventory"))

    form = {
        "title": request.form.get("title", "").strip(),
        "barcode": request.form.get("barcode", "").strip(),
        "status": request.form.get("status", "available"),
        "location": request.form.get("location", "").strip(),
    }
    error = None
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            title_id = catalogue["queries"].find_title_id_by_name(
                cursor, form["title"]
            )
            if title_id is None:
                error = "That title does not exist."
            else:
                copy_id = catalogue["queries"].create_copy(
                    cursor,
                    title_id=title_id,
                    barcode=form["barcode"],
                    status=form["status"],
                    location=form["location"],
                )
                _allocate_if_available(cursor, copy_id, form["status"])
                connection.commit()
    except Exception as exc:
        error = str(exc)

    if error:
        return _render_inventory(catalogue, error=error, copy_form=form)
    flash("Copy registered.")
    return redirect(url_for("catalogue.inventory"))


# 处理修改副本状态的表单提交（仅馆员）。
@catalogue_bp.post("/copies/<int:copy_id>/status")
@librarian_required
def update_copy_status(copy_id):
    if not csrf_is_valid():
        return reject_csrf()
    catalogue = load_catalogue()
    if catalogue is None:
        flash("Updating copy status is not implemented yet.")
        return redirect(url_for("catalogue.inventory"))
    title_id = request.form.get("title_id", type=int)
    new_status = request.form.get("status", "")
    try:
        with catalogue["connect"]() as connection, connection.cursor() as cursor:
            catalogue["queries"].update_copy_status(
                cursor,
                copy_id,
                new_status,
                location=request.form.get("location", ""),
            )
            _allocate_if_available(cursor, copy_id, new_status)
            connection.commit()
    except Exception as exc:
        flash(str(exc))
    else:
        flash("Copy status updated.")
    if title_id:
        return redirect(url_for("catalogue.title_detail", title_id=title_id))
    return redirect(url_for("catalogue.inventory"))
