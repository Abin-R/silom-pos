"""DRF serializers — shape the JSON over the wire so it matches what the
existing frontend already sends and expects."""
from django.db import transaction
from rest_framework import serializers

from . import add_ons, dry_ice, images, inventory_history, loyalty, stock_units
from .customers import to_e164
from .models import (
    Branch, Category, Product, StockMovement, Customer,
    RESERVED_STOCK_TYPE_MESSAGE, is_reserved_stock_type,
    Settings, Order, OrderItem, ParkedOrder, Shift, ShiftMovement,
    DrawerCategory, StockDocument, StockDocumentItem, StockOutReason, StockInReason,
    SuggestionOverride,
)


class BranchSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=False, required=False)
    # Surface the first cashier's email so the edit screen can display + update
    # it without an extra round trip.  One-cashier-per-branch is the assumption
    # baked into the create flow; if admin manually assigns multiple, we just
    # show the first.
    cashier_email = serializers.SerializerMethodField()
    # Not the old per-branch tick any more: whether this branch's till does
    # loyalty, as the server decides it (linked to a CRM shop and inside
    # CRM_BRANCHES).  Keeps the name the till app already reads.
    crm_loyalty_enabled = serializers.SerializerMethodField()
    # Declared, and with no validators, purely to keep DRF's own uniqueness
    # machinery off this field: ``branch_pos_id_unique_when_set`` would
    # otherwise generate a UniqueValidator whose message ("branch with this pos
    # id already exists") names no branch, which is the one fact the person
    # fixing the clash needs.  ``validate_pos_id`` below does the check instead.
    pos_id = serializers.CharField(
        max_length=64, required=False, allow_blank=True, validators=[])

    class Meta:
        model = Branch
        # ``self_order_enabled`` lets the POS app switch the whole self-ordering
        # feature off per branch (no print poller, no QR screen), so a branch
        # that doesn't use it runs exactly as it did before.  Not a secret — the
        # payment credentials on Branch are deliberately NOT exposed here.
        #
        # ``crm_loyalty_enabled`` is the same idea for the CRM loyalty panel:
        # the till reads it once and, when it is off, never asks the backend
        # about a customer's points at all.  The server refuses those calls
        # anyway, but a branch outside the rollout should make *no request*
        # rather than a request that is politely declined.
        fields = ['id', 'name', 'code', 'address', 'phone', 'tax_id', 'pos_id',
                  'peak_account_code', 'active', 'created_at', 'cashier_email',
                  'self_order_enabled', 'crm_loyalty_enabled', 'is_cs']
        # ``is_cs``: a till signed in to the customer-service branch prints
        # that branch's kitchen slips (bravepos.cs_orders.claim_due_slips).
        read_only_fields = ['created_at', 'cashier_email', 'self_order_enabled',
                            'crm_loyalty_enabled', 'is_cs']
        # The other half of that: from the same constraint DRF also builds a
        # serializer-level UniqueTogetherValidator, and that one forces every
        # field it covers to be *required* on create — a new branch normally has
        # no machine number yet, so branch creation would start 400-ing.
        validators = []

    def get_crm_loyalty_enabled(self, obj):
        return loyalty.enabled_for(obj)

    def get_cashier_email(self, obj):
        # BranchViewSet prefetches these for list views; a lone branch (create,
        # update, other callers) still queries for itself.
        cashiers = getattr(obj, 'cashiers_by_age', None)
        if cashiers is not None:
            s = cashiers[0] if cashiers else None
        else:
            s = obj.staff.filter(role='cashier').order_by('created_at').first()
        return s.email if s else ''

    def validate_pos_id(self, value):
        """One Revenue Department machine number, one branch.

        The database enforces this too (``branch_pos_id_unique_when_set``), but
        an IntegrityError reaches the caller as a 500 — this turns it into a 400
        that names the branch already holding the number.  Blank is always
        allowed: it means "not registered yet", which any number of branches
        may be.
        """
        value = (value or '').strip()
        if not value:
            return value
        clash = Branch.objects.filter(pos_id=value)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        other = clash.first()
        if other:
            raise serializers.ValidationError(
                f'POS ID "{value}" already belongs to {other.name}.'
            )
        return value


class CategorySerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=False, required=False)

    class Meta:
        model = Category
        fields = ['id', 'name', 'name_th', 'color', 'order', 'source', 'active']


class ProductSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=False, required=False)
    category_id = serializers.UUIDField(required=False, allow_null=True)
    # Read-only, for the till's stock in: the product's own unit, and the
    # units it is bought in (``stock_units.buy_units``) — ``[]`` unless its
    # branch has buying units (``dry_ice.enabled_for``).
    unit_name = serializers.SerializerMethodField()
    buy_units = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'name_th', 'category_id',
            'price', 'cost', 'stock', 'sku', 'barcode',
            'image_url', 'image_base64',
            'is_favorite', 'tax_type',
            'active', 'sort_order',
            'unit_name', 'buy_units',
        ]

    def get_unit_name(self, obj):
        return obj.unit.name if obj.unit_id else ''

    def get_buy_units(self, obj):
        # ProductViewSet decides once for the whole list (its branch); a
        # caller that does not ask per product.
        enabled = self.context.get('buy_units_enabled')
        if enabled is None:
            enabled = dry_ice.enabled_for(obj.branch) if obj.branch_id else False
        return stock_units.buy_units(obj) if enabled else []

    # Both image fields are unbounded TextFields holding base64 ``data:`` URIs.
    # The app resizes before sending, but that is the *client's* promise —
    # ``image_url`` is a free-text field a paste can bypass entirely, and an
    # older build may not resize at all.  Capping here means the cap holds for
    # every writer of this API, now and later.  Oversized is normalised rather
    # than rejected: a 400 on save would lose the whole product edit over an
    # image, which is not a trade the cashier asked for.  See bravepos.images.
    def validate_image_url(self, value):
        return images.normalize(value)

    # The till's product list asks for small photos (``till_thumbnails`` in
    # the context, set by ProductViewSet); the stored photo is untouched.
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get('till_thumbnails'):
            for field in ('image_url', 'image_base64'):
                if data.get(field):
                    data[field] = images.thumbnail(data[field])
        return data

    def validate_image_base64(self, value):
        return images.normalize(value)

    # The Shopster product ID (``barcode``): unique among the branch's on-sale
    # products, because every sync matches copies by it.  Required when it is
    # sent at all, and on create for callers that opt in — Shopster always,
    # the till once ``TILL_REQUIRES_PRODUCT_BARCODE`` is on.  That switch
    # exists because installed till builds without the field must keep being
    # able to add products until the app update with the field has reached
    # them.  An old build's edit never sends ``barcode``, so it is unaffected.
    def validate(self, attrs):
        attrs = super().validate(attrs)
        from django.conf import settings
        from . import catalog

        creating = self.instance is None
        if 'barcode' in attrs:
            attrs['barcode'] = (attrs['barcode'] or '').strip()
        sent = 'barcode' in attrs
        barcode = attrs['barcode'] if sent else getattr(self.instance, 'barcode', '')
        require = self.context.get('require_barcode')
        if require is None:
            require = getattr(settings, 'TILL_REQUIRES_PRODUCT_BARCODE', False)
        # Missing is refused when this caller requires it, or when an edit
        # sends it blank (clearing it).  An edit that does not send it is fine.
        if not barcode and ((creating and require) or (sent and not creating)):
            raise serializers.ValidationError(
                {'barcode': ['Shopster product ID is required.']})

        active = attrs.get('active', getattr(self.instance, 'active', True))
        branch = self.context.get('branch') or getattr(self.instance, 'branch', None)
        if branch is None:
            request = self.context.get('request')
            sess = getattr(request, 'session_obj', None) if request else None
            branch = getattr(sess, 'branch', None)
        if barcode and active and branch is not None:
            other = catalog.barcode_taken(
                branch, barcode,
                exclude_pk=self.instance.pk if self.instance else None)
            if other is not None:
                raise serializers.ValidationError({'barcode': [
                    f'Shopster product ID {barcode} is already used by '
                    f'"{other.name}" in this branch.']})

        # One product per name per branch, Removed ones included
        # (``product_name_unique_per_branch``).  Checked here so a clash is a
        # 400 that names the holder, not a database error.
        if 'name' in attrs:
            attrs['name'] = catalog.normalize_name(attrs['name'])
            if not attrs['name']:
                raise serializers.ValidationError({'name': ['Product name is required.']})
            if branch is not None:
                holder = catalog.name_taken(
                    branch, attrs['name'],
                    exclude_pk=self.instance.pk if self.instance else None)
                if holder is not None:
                    where = 'on sale' if holder.active else 'under Removed'
                    raise serializers.ValidationError({'name': [
                        f'"{holder.name}" already exists in this branch ({where}).']})
        return attrs

    # The opening count is a stock change like any other, so it gets its movement:
    # without one the product's history starts mid-air and nothing that looks
    # for "what touched this product's stock" (the Grab sync's change feed, the
    # Inventory screen's ledger) can see where the first units came from.
    def create(self, validated_data):
        from django.db import transaction

        with transaction.atomic():
            product = super().create(validated_data)
            opening = int(product.stock or 0)
            if opening:
                request = self.context.get('request')
                staff = getattr(getattr(request, 'session_obj', None), 'staff', None)
                StockMovement.objects.create(
                    branch=product.branch, product=product, product_name=product.name,
                    type='in' if opening > 0 else 'adjust', qty=opening,
                    note='Opening stock', staff=staff,
                    created_by=(staff.name if staff else '') or '',
                )
        return product

    # ``stock`` is the opening count on create and nothing after.  Stock moves
    # through stock movements / documents so every change is on record; the
    # till's Edit Product form used to send back the number it loaded, which
    # silently undid any sale rung up while the form was open.  Dropped here
    # rather than only in the app so installed builds stop doing it too.
    def update(self, instance, validated_data):
        validated_data.pop('stock', None)
        return super().update(instance, validated_data)


class SaleWindowSerializer(serializers.Serializer):
    """One launch → discontinue period, as Shopster sends it.

    Same rules as the backoffice form: either end may be blank, both are
    inclusive, and a discontinue date before its launch is refused.
    """
    launch_date = serializers.DateField(required=False, allow_null=True)
    discontinue_date = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        start, end = attrs.get('launch_date'), attrs.get('discontinue_date')
        if start and end and end < start:
            raise serializers.ValidationError(
                f'Discontinue date {end} is before its launch date {start}.')
        return attrs


class CustomerSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=False, required=False)
    # The Add-Customer form leaves the date of birth empty most of the time and
    # sends "" for it.  DRF's DateField rejects "" outright, so accept it and
    # store NULL instead of failing the whole save over an optional field.
    birth_date = serializers.DateField(required=False, allow_null=True)
    # The till posts `null` for an empty phone box and the back office posts
    # "".  Both mean "no number on file", so both are accepted here and
    # `validate_phone` settles them on the one the column stores.  Without
    # `allow_null` the till's version came back as a 400 the cashier could do
    # nothing about ("This field may not be null"), which is how a customer
    # with only a name became unsaveable.
    # Declared with no validators, which also keeps DRF's own uniqueness
    # machinery off the field: from ``unique=True`` it would otherwise build a
    # UniqueValidator whose message ("customer with this phone already exists")
    # names nobody — and who already has the number is the one thing the
    # cashier needs to know.  ``validate_phone`` below does the check instead.
    phone = serializers.CharField(
        max_length=32, required=False, allow_blank=True, allow_null=True,
        validators=[])

    class Meta:
        model = Customer
        fields = [
            'id', 'name', 'phone', 'last_visit', 'color',
            'last_name', 'gender', 'birth_date', 'group',
            'tax_id', 'tax_branch', 'address', 'email', 'crm_member_id',
        ]
        # Set only by picking a CRM member (loyalty.customer_for_member).
        read_only_fields = ['crm_member_id']

    def validate_birth_date(self, value):
        return value or None

    def validate_phone(self, value):
        """No number on file, or a number no other customer holds.

        An empty string and null are one fact — nobody has to have a phone —
        and any number of customers may share it, which is why the column
        stores it as NULL rather than "".

        A real number belongs to one customer.  The database enforces that too,
        but an IntegrityError reaches the caller as a 500; this turns it into a
        400 that names the customer already holding the number, which is what
        lets the till offer them instead of failing at the counter.
        """
        # Normalised *before* the lookup, not after: the column holds E.164,
        # so a number typed 026625644 has to be compared as +6626625644 or the
        # clash is missed here and surfaces as an IntegrityError 500 instead.
        value = to_e164(value)
        if not value:
            return None
        clash = Customer.objects.filter(phone=value)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        other = clash.first()
        if other:
            raise serializers.ValidationError(
                f'{other.name} already uses this number.'
            )
        return value

    def to_internal_value(self, data):
        if isinstance(data, dict) and data.get('birth_date') == '':
            data = {**data, 'birth_date': None}
        return super().to_internal_value(data)


class SettingsSerializer(serializers.ModelSerializer):
    def update(self, instance, validated_data):
        """Apply submitted fields to a freshly locked settings row.

        ``production_cutoff`` is read-only, but DRF's default update still
        saves every field on ``instance``. A stale POS serializer instance can
        therefore restore an old cutoff while changing an unrelated setting.
        """
        with transaction.atomic():
            current = Settings.objects.select_for_update().get(pk=instance.pk)
            for attr, value in validated_data.items():
                setattr(current, attr, value)
            if validated_data:
                current.save(update_fields=list(validated_data))
            return current

    class Meta:
        model = Settings
        fields = '__all__'
        # Older till clients may continue sending this key; DRF ignores a
        # read-only field rather than letting a POS PUT bypass the append-only
        # admin policy transition.
        # force_app_update is the backoffice's off switch for forced till
        # updates; a till must not be able to switch it off for everyone.
        read_only_fields = ('id', 'production_cutoff', 'force_app_update')


class OrderItemSerializer(serializers.ModelSerializer):
    product_id = serializers.UUIDField(required=False, allow_null=True)
    category_id = serializers.UUIDField(required=False, allow_null=True)

    # Add-on lines (see OrderItem.parent): ``parent_id`` names the line an
    # add-on was added to, so a reprint can print it underneath.  Output only.
    id = serializers.UUIDField(read_only=True)
    parent_id = serializers.UUIDField(read_only=True)
    add_on_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = OrderItem
        # ``suggested`` marks a line the cashier added from the upsell strip.
        # Optional on the way in — the self-order client never sends it, and
        # an older till bundle won't either, so both default to False.
        fields = [
            'id', 'product_id', 'name', 'price', 'qty', 'discount',
            'category_id', 'category_name', 'suggested',
            'parent_id', 'add_on_id',
        ]


class OrderSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    items = OrderItemSerializer(many=True)
    customer_id = serializers.UUIDField(required=False, allow_null=True)
    # Branch is the *Order's* branch, not the global Settings.branch.
    # Needed so the reprint flow can render the correct branch label
    # on the receipt (otherwise every receipt prints "Main").  Both
    # fields are method-based to handle Order.branch being null
    # without raising AttributeError.
    branch_id = serializers.SerializerMethodField()
    branch_name = serializers.SerializerMethodField()
    # The Revenue Department's approved machine number for the till that rang
    # this bill up.  Comes from the *Branch*, never from Settings: Settings
    # holds one shop-wide value, so a receipt printed at Silom used to carry
    # BIO HOUSE's registered number.  A branch with no RD number yet returns
    # "" and the receipt then omits the POS ID line entirely, which is the only
    # safe answer — asserting someone else's machine number on a tax invoice is
    # worse than printing none.
    branch_pos_id = serializers.SerializerMethodField()
    # True once the bill is too old to be voided or refunded; the till hides
    # both buttons.  Worked out here because a tablet's clock can be wrong.
    cancel_closed = serializers.SerializerMethodField()
    # The free items given with the bill (Order.free_items), for the reprint
    # to print beside the bought ones.  Dry-ice branches only for now: other
    # tills get [] and print the slip as before.
    free_items = serializers.SerializerMethodField()

    def get_cancel_closed(self, obj):
        return inventory_history.order_is_closed(obj)

    def get_free_items(self, obj):
        if not obj.branch_id or not dry_ice.enabled_for(obj.branch):
            return []
        return obj.free_items or []

    def to_representation(self, instance):
        # Each add-on line right under the line it was added to.
        data = super().to_representation(instance)
        data['items'] = add_ons.under_parents(
            data.get('items') or [], lambda it: it.get('id'), lambda it: it.get('parent_id'))
        return data

    def get_branch_id(self, obj):
        return str(obj.branch_id) if obj.branch_id else None

    def get_branch_name(self, obj):
        return obj.branch.name if obj.branch_id else ""

    def get_branch_pos_id(self, obj):
        return obj.branch.pos_id if obj.branch_id else ""

    class Meta:
        model = Order
        fields = [
            'id', 'order_number', 'items',
            'branch_id', 'branch_name', 'branch_pos_id',
            'subtotal', 'discount_type', 'discount_value', 'discount_amount', 'total',
            'vat_amount', 'processing_fee', 'processing_fee_vat',
            'payment_method', 'paid_amount', 'change',
            'status', 'source',
            # The number the customer is called by. Server-assigned per branch
            # per day; the receipt used to derive it from the last two digits of
            # the global order_number, which collided across branches.
            'queue_number',
            # Order type for the slip; blank without the branch's shared queue.
            'receipt_order_type',
            'customer_id', 'customer_name',
            'beam_charge_id', 'beam_link_id', 'omise_link_id', 'omise_charge_id',
            'delivery_provider', 'delivery_status',
            'created_at', 'created_time', 'staff',
            'voided_by', 'voided_at', 'cancel_type', 'beam_refund_id', 'beam_refund_error',
            'cancel_closed', 'free_items',
            # Buyer details captured when a full tax invoice is issued for this
            # bill.  Exposed read-only so Transactions can tell which bills
            # already have one and prefill the form on a re-issue; writes go
            # through the dedicated /orders/<id>/tax-invoice endpoint.
            'pos_tax_invoice',
        ]
        read_only_fields = [
            'order_number', 'queue_number', 'receipt_order_type', 'created_at', 'voided_by', 'voided_at',
            'cancel_type', 'beam_refund_id', 'beam_refund_error', 'pos_tax_invoice',
        ]


class ParkedOrderSerializer(serializers.ModelSerializer):
    class Meta:
        model = ParkedOrder
        fields = ['id', 'name', 'items', 'customer_id', 'customer_name', 'created_at']
        read_only_fields = ['created_at']


class StockMovementSerializer(serializers.ModelSerializer):
    product_id = serializers.UUIDField()

    class Meta:
        model = StockMovement
        fields = [
            'id', 'product_id', 'product_name', 'type', 'qty',
            'note', 'document_no', 'created_by', 'created_at',
        ]
        read_only_fields = ['created_at', 'product_name', 'document_no', 'created_by']


class ShiftSerializer(serializers.ModelSerializer):
    class Meta:
        model = Shift
        fields = '__all__'


class ShiftMovementSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShiftMovement
        fields = '__all__'


class DrawerCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = DrawerCategory
        fields = ['id', 'type', 'name', 'name_th', 'sort_order', 'active']


class StockOutReasonSerializer(serializers.ModelSerializer):
    class Meta:
        model = StockOutReason
        fields = ['id', 'name', 'name_th', 'sort_order', 'active', 'is_waste']
        # Set on the backoffice's Manage stock out types page only.
        read_only_fields = ['is_waste']

    def validate_name(self, value):
        if is_reserved_stock_type(value):
            raise serializers.ValidationError(RESERVED_STOCK_TYPE_MESSAGE)
        return value


class StockInReasonSerializer(serializers.ModelSerializer):
    class Meta:
        model = StockInReason
        fields = ['id', 'name', 'name_th', 'sort_order', 'active']

    def validate_name(self, value):
        if is_reserved_stock_type(value):
            raise serializers.ValidationError(RESERVED_STOCK_TYPE_MESSAGE)
        return value


class StockDocumentItemSerializer(serializers.ModelSerializer):
    product_id = serializers.UUIDField(required=False, allow_null=True)

    class Meta:
        model = StockDocumentItem
        fields = [
            'id', 'product_id', 'barcode', 'product_name',
            'qty', 'price', 'discount', 'total',
            'before_qty', 'reconcile_qty',
            'entry_unit', 'entry_qty', 'entry_factor', 'entry_price',
        ]
        read_only_fields = ['id', 'entry_unit', 'entry_qty', 'entry_factor', 'entry_price']


class StockDocumentSerializer(serializers.ModelSerializer):
    items = StockDocumentItemSerializer(many=True)

    class Meta:
        model = StockDocument
        fields = [
            'id', 'type', 'document_no', 'document_name', 'adjust_type',
            'ref_no', 'vendor', 'receiver', 'reason',
            'note', 'tax_included', 'avg_cost',
            'subtotal', 'discount', 'tax', 'total',
            'created_by', 'created_at', 'items',
        ]
        read_only_fields = ['id', 'document_no', 'created_by', 'created_at']


class SuggestionOverrideSerializer(serializers.ModelSerializer):
    """Admin pins and blocks for the cashier upsell strip.

    Product names are read-only passengers so the settings list can render a
    row without a second fetch of the whole catalogue.
    """
    product_name = serializers.CharField(source='product.name', read_only=True)
    trigger_name = serializers.CharField(source='trigger.name', read_only=True, default='')

    class Meta:
        model = SuggestionOverride
        fields = [
            'id', 'mode', 'trigger', 'trigger_name', 'product', 'product_name',
            'sort_order', 'note', 'active', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def validate(self, attrs):
        """A pin that suggests the very thing that triggered it is a no-op —
        the endpoint drops anything already in the cart, so this would silently
        do nothing and read as a bug in the strip rather than in the rule."""
        trigger = attrs.get('trigger', getattr(self.instance, 'trigger', None))
        product = attrs.get('product', getattr(self.instance, 'product', None))
        if trigger is not None and product is not None and trigger.pk == product.pk:
            raise serializers.ValidationError(
                {'product': 'Trigger and suggested product must differ.'}
            )
        return attrs
