from django.contrib.auth import views as auth_views
from django.urls import path

from . import addon_views, calendar_peak_views, cs_views, periodic_check_views, production_views, views

app_name = "backoffice"

urlpatterns = [
    # Auth — Django's built-in LoginView/LogoutView. No signup; admins are
    # provisioned via `manage.py createsuperuser`.
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="backoffice/login.html",
            redirect_authenticated_user=True,
        ),
        name="login",
    ),
    path(
        "logout/",
        auth_views.LogoutView.as_view(next_page="backoffice:login"),
        name="logout",
    ),

    # The design system's stylesheet. Served by Django, not `staticfiles` —
    # see `views.backoffice_css` for why. Unauthenticated so the login page
    # can load it.
    path("app.css", views.backoffice_css, name="app_css"),
    path("favicon.png", views.backoffice_icon, {"name": "favicon"}, name="favicon"),
    path("apple-touch-icon.png", views.backoffice_icon, {"name": "apple_touch_icon"},
         name="apple_touch_icon"),

    # Product photos as separate cacheable resources rather than base64
    # inlined into the catalogue markup — see `views.product_image`.
    path("products/<uuid:product_id>/image", views.product_image,
         name="product_image"),

    path("", views.dashboard, name="home"),
    path("dashboard", views.dashboard, name="dashboard"),
    # Custom Pay options on the till
    path("payment-types", views.payment_types, name="payment_types"),
    # The PEAK receipt link in Grab / SilomPOS calendar events (shopify_django_app).
    path("peak/create-receipt/<str:title>/", calendar_peak_views.calendar_peak_receipt,
         name="calendar_peak_receipt"),
    # Customer-service orders: the take-order page's JSON API (cs_views).
    path("cs/take-order", cs_views.take_order_page, name="cs_take_order"),
    path("cs/take-order/<uuid:order_id>", cs_views.take_order_page, name="cs_take_order_edit"),
    path("cs/orders", cs_views.orders_page, name="cs_orders"),
    path("cs/orders/export-sheet", cs_views.orders_export_sheet, name="cs_orders_export_sheet"),
    path("cs/orders/assign-driver", cs_views.orders_assign_driver, name="cs_orders_assign_driver"),
    path("cs/drivers", cs_views.drivers_page, name="cs_drivers"),
    path("cs/drivers/new", cs_views.driver_new, name="cs_driver_new"),
    path("cs/drivers/<uuid:driver_id>", cs_views.driver_edit, name="cs_driver_edit"),
    path("cs/api/options", cs_views.options, name="cs_options"),
    path("cs/api/customer", cs_views.customer_lookup, name="cs_customer_lookup"),
    path("cs/api/quote", cs_views.delivery_quote, name="cs_delivery_quote"),
    path("cs/api/orders", cs_views.order_create, name="cs_order_create"),
    path("cs/api/orders/<uuid:order_id>", cs_views.order_detail, name="cs_order_detail"),
    path("cs/api/orders/<uuid:order_id>/place", cs_views.order_place, name="cs_order_place"),
    path("cs/api/orders/<uuid:order_id>/cancel", cs_views.order_cancel, name="cs_order_cancel"),
    path("cs/api/orders/<uuid:order_id>/fulfil", cs_views.order_fulfil, name="cs_order_fulfil"),
    path("cs/api/orders/<uuid:order_id>/reprint", cs_views.order_reprint, name="cs_order_reprint"),
    path("cs/api/orders/<uuid:order_id>/tax-invoice.pdf", cs_views.order_tax_invoice, name="cs_order_tax_invoice"),
    path("settings/tax-invoice-signature", views.tax_invoice_signature, name="tax_invoice_signature"),
    path("cs/api/orders/<uuid:order_id>/beam-link", cs_views.order_beam_link, name="cs_order_beam_link"),
    path("cs/api/orders/<uuid:order_id>/slips", cs_views.order_slip_upload, name="cs_order_slip_upload"),
    path("cs/api/orders/<uuid:order_id>/references/<uuid:slip_id>/remove", cs_views.order_reference_remove,
         name="cs_order_reference_remove"),
    path("cs/api/orders/<uuid:order_id>/reprint-slip", cs_views.order_reprint_slip,
         name="cs_order_reprint_slip"),
    path("cs/api/orders/<uuid:order_id>/delivery-status", cs_views.order_delivery_status,
         name="cs_order_delivery_status"),
    path("cs/api/orders/<uuid:order_id>/logistics-summary", cs_views.order_logistics_summary,
         name="cs_order_logistics_summary"),
    path("cs/api/orders/<uuid:order_id>/slips/<uuid:slip_id>.jpg", cs_views.order_slip_image,
         name="cs_order_slip_image"),
    path("payment-types/<uuid:type_id>/edit", views.payment_type_edit, name="payment_type_edit"),
    path("payment-types/<uuid:type_id>/toggle", views.payment_type_toggle, name="payment_type_toggle"),
    path("payment-types/<uuid:type_id>/delete", views.payment_type_delete, name="payment_type_delete"),
    path("payment-types/<uuid:type_id>/move/<str:direction>", views.payment_type_move, name="payment_type_move"),

    path("transactions", views.transactions, name="transactions"),
    path("transactions/export", views.transactions_export, name="transactions_export"),
    path("transactions/late/<uuid:draft_id>/<str:action>", views.late_payment_settle,
         name="late_payment_settle"),
    path("receipt/<str:order_number>/print", views.receipt_print, name="receipt_print"),

    # Sales reports
    path("report/daily", views.report_daily, name="report_daily"),
    # `daily/export` must precede `daily/<date_str>` so it isn't captured as a date.
    path("report/daily/export", views.report_daily_export, name="report_daily_export"),
    path("report/daily/<str:date_str>", views.report_daily_detail, name="report_daily_detail"),
    path("report/daily/<str:date_str>/export", views.report_daily_detail_export, name="report_daily_detail_export"),
    path("report/sell", views.report_sell, name="report_sell"),
    path("report/sell/export", views.report_sell_export, name="report_sell_export"),
    path("report/sku", views.report_sku, name="report_sku"),
    path("report/tax", views.report_tax, name="report_tax"),
    path("report/tax/export", views.report_tax_export, name="report_tax_export"),
    path("report/sku/export", views.report_sku_export, name="report_sku_export"),
    path("report/add-ons", addon_views.report_add_on, name="report_add_on"),
    path("report/add-ons/export", addon_views.report_add_on_export, name="report_add_on_export"),

    # Inventory
    path("inventory", views.inventory_summary, name="inventory"),
    path("inventory/export", views.inventory_export, name="inventory_export"),
    path("inventory/stock-in", views.stock_in_report, name="stock_in"),
    path("inventory/stock-in/export", views.stock_in_export, name="stock_in_export"),
    path("inventory/stock-in/types", views.stock_in_types, name="stock_in_types"),
    path("inventory/stock-in/types/<uuid:type_id>/delete", views.stock_in_type_delete, name="stock_in_type_delete"),
    path("inventory/stock-in/new", views.stock_in_new, name="stock_in_new"),
    path("inventory/stock-out", views.stock_out_report, name="stock_out"),
    path("inventory/stock-out/export", views.stock_out_export, name="stock_out_export"),
    path("inventory/stock-out/new", views.stock_out_new, name="stock_out_new"),
    path("inventory/stock-out/types", views.stock_out_types, name="stock_out_types"),
    path("inventory/stock-out/types/<uuid:type_id>/delete", views.stock_out_type_delete,
         name="stock_out_type_delete"),
    path("inventory/stock-out/types/<uuid:type_id>/waste", views.stock_out_type_waste,
         name="stock_out_type_waste"),
    path("inventory/stock-in/<uuid:doc_id>", views.stock_in_document, name="stock_in_document"),
    path("inventory/stock-out/<uuid:doc_id>", views.stock_out_document, name="stock_out_document"),
    path("inventory/stock-in/<uuid:doc_id>/edit", views.stock_in_document_edit,
         name="stock_in_document_edit"),
    path("inventory/stock-out/<uuid:doc_id>/edit", views.stock_out_document_edit,
         name="stock_out_document_edit"),
    path("inventory/stock-images/<uuid:image_id>", views.stock_document_image,
         name="stock_document_image"),
    path("inventory/check-stock", views.check_stock_list, name="check_stock"),
    path("inventory/check-stock/new", views.check_stock_new, name="check_stock_new"),
    path("inventory/check-stock/<uuid:doc_id>", views.check_stock_document, name="check_stock_document"),
    path("inventory/check-stock/<uuid:doc_id>/delete", views.check_stock_delete, name="check_stock_delete"),
    path("inventory/periodic-check", periodic_check_views.periodic_check, name="periodic_check"),
    path("inventory/periodic-checks", periodic_check_views.periodic_checks, name="periodic_checks"),

    # Production requests — branches ask the central kitchen for stock
    path("production/request", production_views.production_request, name="production_request"),
    path("production/requests", production_views.production_requests, name="production_requests"),
    path("production/kitchen", production_views.production_kitchen, name="production_kitchen"),
    path("production/kitchen/export", production_views.production_kitchen_export,
         name="production_kitchen_export"),
    path("production/packing", production_views.production_packing, name="production_packing"),
    path("production/delivery-dates", production_views.production_delivery_dates,
         name="production_delivery_dates"),
    path("production/packing/export", production_views.production_packing_export,
         name="production_packing_export"),

    # Products
    path("products", views.product_list, name="product_list"),
    path("products/new", views.product_new, name="product_new"),
    path("products/sync", views.product_sync, name="product_sync"),
    path("branches/sync", views.branch_sync, name="branch_sync"),
    path("products/bulk-add", views.product_bulk_add, name="product_bulk_add"),
    path("products/bulk-edit", views.product_bulk_edit, name="product_bulk_edit"),
    path("products/<uuid:product_id>", views.product_detail, name="product_detail"),
    path("products/<uuid:product_id>/archive", views.product_archive, name="product_archive"),
    path("products/<uuid:product_id>/channels", views.product_channels, name="product_channels"),
    path("products/<uuid:product_id>/restore", views.product_restore, name="product_restore"),
    path("products/reorder", views.product_reorder, name="product_reorder"),

    # Categories
    path("categories", views.category_list, name="category_list"),
    path("categories/new", views.category_new, name="category_new"),
    path("categories/<uuid:category_id>", views.category_detail, name="category_detail"),
    path("categories/<uuid:category_id>/delete", views.category_delete, name="category_delete"),
    path("categories/parents", views.parent_category_list, name="parent_category_list"),
    path("categories/parents/new", views.parent_category_new, name="parent_category_new"),
    path("categories/parents/<uuid:parent_id>", views.parent_category_detail, name="parent_category_detail"),
    path("categories/parents/<uuid:parent_id>/delete", views.parent_category_delete, name="parent_category_delete"),

    # Discount types (the till's discount dropdown)
    path("discounts", views.discount_list, name="discount_list"),
    path("discounts/new", views.discount_new, name="discount_new"),
    path("discounts/<uuid:discount_id>", views.discount_detail, name="discount_detail"),
    path("discounts/<uuid:discount_id>/delete", views.discount_delete, name="discount_delete"),

    # Units
    path("add-ons", addon_views.add_on_list, name="add_on_list"),
    path("add-ons/new", addon_views.add_on_new, name="add_on_new"),
    path("add-ons/<uuid:add_on_id>", addon_views.add_on_detail, name="add_on_detail"),
    path("add-ons/<uuid:add_on_id>/delete", addon_views.add_on_delete, name="add_on_delete"),
    path("add-on-categories", addon_views.add_on_category_list, name="add_on_category_list"),
    path("add-on-categories/new", addon_views.add_on_category_new, name="add_on_category_new"),
    path("add-on-categories/<uuid:category_id>", addon_views.add_on_category_detail,
         name="add_on_category_detail"),
    path("add-on-categories/<uuid:category_id>/delete", addon_views.add_on_category_delete,
         name="add_on_category_delete"),
    path("units", views.unit_list, name="unit_list"),
    path("units/new", views.unit_new, name="unit_new"),
    path("units/create-ajax", views.unit_create_ajax, name="unit_create_ajax"),
    path("units/<uuid:unit_id>", views.unit_detail, name="unit_detail"),
    path("units/<uuid:unit_id>/delete", views.unit_delete, name="unit_delete"),

    # Staff (POS PIN logins)
    path("staff", views.staff_list, name="staff_list"),
    path("staff/new", views.staff_new, name="staff_new"),
    path("staff/<uuid:staff_id>", views.staff_detail, name="staff_detail"),
    path("staff/<uuid:staff_id>/delete", views.staff_delete, name="staff_delete"),
    path("staff/<uuid:staff_id>/pin", views.staff_pin_reveal, name="staff_pin_reveal"),

    # Backoffice users (web logins — username or email + password)
    path("users", views.user_list, name="user_list"),
    path("users/new", views.user_new, name="user_new"),
    path("users/<uuid:staff_id>", views.user_detail, name="user_detail"),
    path("users/<uuid:staff_id>/reset-password", views.user_reset_password, name="user_reset_password"),
    path("users/<uuid:staff_id>/revoke", views.user_delete, name="user_delete"),
    # Your own password — every role (middleware.EVERY_ROLE_URL_NAMES)
    path("account/password", views.change_password, name="change_password"),

    # Customers
    path("customers", views.customer_list, name="customer_list"),
    path("customers/<uuid:customer_id>", views.customer_detail, name="customer_detail"),

    # Audit log
    path("audit", views.audit_log, name="audit_log"),
    path("audit/export", views.audit_log_export, name="audit_log_export"),

    # Shops & Branches
    path("branches", views.branch_list, name="branch_list"),
    path("branches/new", views.branch_new, name="branch_new"),
    path("branches/grab-store", views.branch_grab_store, name="branch_grab_store"),
    path("branches/<uuid:branch_id>", views.branch_detail, name="branch_detail"),

    # App releases — the Android APK the tills install, listed at /app/
    path("app-releases", views.app_release_list, name="app_release_list"),
    path("app-releases/new", views.app_release_new, name="app_release_new"),
    path("app-releases/<uuid:release_id>", views.app_release_detail,
         name="app_release_detail"),
    path("app-releases/<uuid:release_id>/delete", views.app_release_delete,
         name="app_release_delete"),

    # Devices — which tablet runs which app version / OTA, by branch
    path("devices", views.devices, name="devices"),

    # Ninja delivery windows — stored in the Shopify Django app
    path("ninja-windows", views.ninja_windows, name="ninja_windows"),

    # Shop-level settings (singleton)
    path("setting/shop", views.shop_settings, name="shop_settings"),
]
