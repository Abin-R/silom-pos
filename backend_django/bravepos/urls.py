"""Brave POS API endpoints — same URL surface as the legacy FastAPI backend
so the existing frontend doesn't need to change a single fetch URL."""
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import cs_import_views, grab_views, views

# Register the same ViewSets through two routers — one with the trailing slash,
# one without — so both `/api/categories` (what the frontend sends) and
# `/api/categories/` (what browsers / 3rd-party tools sometimes send) work.
# DRF's DefaultRouter doesn't natively support an optional slash, so this is
# the cleanest way to expose both forms.
def _register(r):
    r.register(r'categories', views.CategoryViewSet, basename='category')
    r.register(r'products', views.ProductViewSet, basename='product')
    r.register(r'customers', views.CustomerViewSet, basename='customer')
    r.register(r'branches', views.BranchViewSet, basename='branch')
    r.register(r'shift-categories', views.DrawerCategoryViewSet, basename='shift-category')
    r.register(r'stock-in-reasons', views.StockInReasonViewSet, basename='stock-in-reason')
    r.register(r'stock-out-reasons', views.StockOutReasonViewSet, basename='stock-out-reason')
    r.register(r'suggestion-overrides', views.SuggestionOverrideViewSet, basename='suggestion-override')

router = DefaultRouter()          # /api/categories/
router_no_slash = DefaultRouter(trailing_slash='')  # /api/categories
_register(router)
# basename collisions are fine — Django routes are matched by path, not by name.
_register(router_no_slash)

urlpatterns = [
    # Healthcheck
    path('', views.api_root),
    # Forced store update switch, read before sign-in.
    path('app-config', views.app_config),

    # Discount presets for the cart-item dropdown (branch-gated).
    path('discount-types', views.discount_types),
    path('discount-types/', views.discount_types),
    path('payment-types', views.payment_types),
    path('payment-types/', views.payment_types),
    path('add-on-categories', views.add_on_categories),
    path('add-on-categories/', views.add_on_categories),

    # Auth — new email/password flow with branch-scoped sessions
    path('auth/login', views.auth_login),
    path('auth/logout', views.auth_logout),
    path('auth/me', views.auth_me),
    path('auth/switch-branch', views.auth_switch_branch),
    # PIN-pad login (current frontend flow): pick branch → pick user → enter PIN.
    path('auth/branch-users', views.auth_branch_users),
    path('auth/pin-login', views.auth_pin_login),
    # Legacy PIN endpoint — keep for backwards compat until everyone migrates.
    path('auth/verify-pin', views.verify_pin),

    # Product creation from Shopster — no session; the body names the branch.
    path('shopster/create-product/', views.shopster_create_product),

    # Grab stock sync — called by the poller with an X-API-Key, no session.
    path('grab/outlets', grab_views.grab_outlets),
    path('cs/tiktok-orders', cs_import_views.tiktok_order_import),
    path('cs/tiktok-orders/<str:order_id>/cancel', cs_import_views.tiktok_order_cancel),
    path('grab/orders/deduct', grab_views.grab_deduct_orders),
    path('grab/heartbeat', grab_views.grab_heartbeat),
    path('grab/stock', grab_views.grab_stock),

    # Settings — single document, GET + PUT.
    path('settings', views.settings_view),

    # CRM loyalty — the till's only door to crm.rollingpinn.com.  The API key
    # never leaves the server, so the app asks here and we make the call.
    path('crm/member', views.crm_member),
    path('crm/members', views.crm_members),
    path('crm/members/pick', views.crm_member_pick),
    # A fresh, short-lived link onto the CRM's own page for one member, so
    # the till can show a customer their points without redrawing them.
    path('crm/viewer-link', views.crm_viewer_link),

    # Orders
    path('orders', views.orders_list_create),
    path('orders/<uuid:order_id>/status', views.order_update_status),
    # Buyer details for a full tax invoice issued from Transactions → Reprint.
    path('orders/<uuid:order_id>/tax-invoice', views.order_tax_invoice),

    # Parked orders
    path('parked-orders', views.parked_orders_list_create),
    path('parked-orders/<uuid:pid>', views.parked_orders_delete),

    # Stock movements
    path('stock-movements', views.stock_movements),

    # Stock documents (multi-line stock-in / stock-out)
    path('stock-documents', views.stock_documents),
    path('stock-documents/<uuid:doc_id>', views.stock_document_detail),

    # Shifts
    path('shifts/current', views.shift_current),
    path('shifts/open', views.shift_open),
    path('shifts/movement', views.shift_movement),
    path('shifts/close', views.shift_close),
    path('shifts/<uuid:shift_id>/summary', views.shift_summary),
    path('shifts', views.shifts_list),

    # Customer stats (manual route — keeps `/customers/` ViewSet clean)
    path('customers/<uuid:customer_id>/stats', views.customer_stats),

    # Dashboard
    path('dashboard', views.dashboard),
    path('dashboard/channels', views.dashboard_channels),

    # Upsell suggestions for the cashier's cart.  POST because the input is
    # a set of cart product ids, not a resource identifier.
    path('suggestions', views.suggestions),
    path('suggestions/status', views.suggestions_status),

    # Beam payment
    path('beam/charge', views.beam_charge_create),
    path('beam/charge/<str:charge_id>', views.beam_charge_status),
    # Beam payment links (credit card)
    path('beam/payment-link', views.beam_link_create),
    path('beam/payment-link/<str:link_id>', views.beam_link_status),

    # Omise payment links (credit card)
    path('omise/link', views.omise_link_create),
    path('omise/link/<str:link_id>', views.omise_link_status),

    # Self-orders (POS side).  The customer-facing half is public and lives at
    # the URL root — see bravepos_api/urls.py.
    path('self-orders/pending', views.self_orders_pending),
    path('cs-slips/pending', views.cs_slips_pending),
    path('cs-slips/<uuid:order_id>/printed', views.cs_slip_printed),
    path('cs-slips/for-order/<uuid:order_id>', views.cs_slip_for_order),
    path('self-orders/refund-due', views.self_orders_refund_due),
    path('orders/filter-options', views.order_filter_options),
    path('self-orders/<uuid:draft_id>/refunded', views.self_order_mark_refunded),
    path('self-orders/<uuid:draft_id>/make-order', views.self_order_make_order),

    # Printer
    path('printers/detect', views.printer_detect),
    path('printers/status', views.printer_status),
    path('print-test', views.print_test),
    path('print-receipt/<uuid:order_id>', views.print_receipt),

    # Demo data
    path('seed', views.seed_data),

    # ViewSet-backed CRUD (categories, products, customers) — both URL forms.
    path('', include(router.urls)),
    path('', include(router_no_slash.urls)),
]
