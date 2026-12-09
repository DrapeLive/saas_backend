import hashlib
from mimetypes import guess_type
from pathlib import PurePosixPath

from django.core import signing
from django.core.files.storage import default_storage
from django.http import FileResponse, HttpResponseRedirect
from django.urls import reverse
from rest_framework.exceptions import NotFound

from apps.customers.models import CustomerDocument
from apps.customers.serializers import CustomerDocumentSerializer
from apps.orders.models import OrderSignature
from apps.products.models import ColorVariant

MEDIA_SALT = "lable-mobile-media-v1"


def version(name):
    return hashlib.sha256(name.encode()).hexdigest()[:24]


def thumbnail_name(name):
    return f"mobile-thumbnails/{version(name)}.webp"


def media_url(scope, resource, root, obj, field):
    token = signing.Signer(salt=MEDIA_SALT).sign_object(
        [resource, str(root), str(obj), version(field.name)]
    )
    path = reverse("mobile-sync-media", kwargs={"token": token})
    return scope.request.build_absolute_uri(path)


def prepare_media(scope, resource, obj, detail, summary):
    if resource == "products":
        variants = {str(v.pk): v for v in obj.color_variants.all()}
        for entry in detail["color_variants"]:
            variant = variants[entry["id"]]
            if variant.image:
                entry["image"] = media_url(
                    scope, "products", obj.pk, variant.pk, variant.image
                )
    elif resource == "customers":
        if scope.role != "agent":
            documents = list(obj.documents.all())
            data = CustomerDocumentSerializer(documents, many=True).data
            for document, entry in zip(documents, data):
                if document.file:
                    entry["file"] = media_url(
                        scope, "customers", obj.pk, document.pk, document.file
                    )
                    entry["mobile_filename"] = PurePosixPath(document.file.name).name
                    entry["mobile_content_type"] = (
                        guess_type(document.file.name)[0] or "application/octet-stream"
                    )
            detail["mobile_documents"] = data
    elif resource == "orders":
        signature = getattr(obj, "signature", None)
        if signature and signature.signature_image and detail.get("signature"):
            detail["signature"]["signature_image"] = media_url(
                scope, "orders", obj.pk, signature.pk, signature.signature_image
            )
        # An order can refer to a product outside a restricted viewer's catalog.
        # The protected media route authorizes that image through the order.
        items = {str(item.pk): item for item in obj.items.all()}
        for payload in (detail, summary):
            for entry in payload.get("items", []):
                item = items.get(str(entry.get("id")))
                if item and item.variant_size.color_variant.image:
                    variant = item.variant_size.color_variant
                    entry["image_url"] = media_url(
                        scope, "order_image", obj.pk, variant.pk, variant.image
                    )


def resolve_media(scope, token, thumbnail):
    try:
        resource, root, object_id, file_version = signing.Signer(
            salt=MEDIA_SALT
        ).unsign_object(token)
    except (signing.BadSignature, ValueError):
        raise NotFound() from None

    root_resource = "orders" if resource == "order_image" else resource
    if (
        root_resource not in scope.kinds
        or not scope.queryset(root_resource).filter(pk=root).exists()
    ):
        raise NotFound()
    if resource == "products":
        obj = ColorVariant.objects.filter(pk=object_id, product_id=root).first()
        field = obj.image if obj else None
    elif resource == "customers" and scope.role != "agent":
        obj = CustomerDocument.objects.filter(
            pk=object_id, customer_id=root, company=scope.company
        ).first()
        field = obj.file if obj else None
    elif resource == "orders":
        obj = OrderSignature.objects.filter(pk=object_id, order_id=root).first()
        field = obj.signature_image if obj else None
    elif resource == "order_image":
        obj = (
            ColorVariant.objects.filter(pk=object_id, sizes__order_items__order_id=root)
            .distinct()
            .first()
        )
        field = obj.image if obj else None
    else:
        field = None
    if not field or version(field.name) != file_version:
        raise NotFound()

    if thumbnail and resource in ("products", "order_image"):
        name = thumbnail_name(field.name)
        if default_storage.exists(name):
            return file_response(default_storage, name, "image/webp")

        from .tasks import request_thumbnail

        if request_thumbnail(field.name):
            return None
    return file_response(
        field.storage,
        field.name,
        guess_type(field.name)[0] or "application/octet-stream",
    )


def file_response(storage, name, content_type):
    try:
        storage.path(name)
    except NotImplementedError:
        # The configured S3 backend provides signed URLs for private objects.
        return HttpResponseRedirect(storage.url(name, expire=120))
    try:
        return FileResponse(storage.open(name, "rb"), content_type=content_type)
    except FileNotFoundError:
        raise NotFound() from None
