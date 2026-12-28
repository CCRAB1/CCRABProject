import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db.models import BooleanField, F, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import Http404, JsonResponse
from django.shortcuts import render
from geojson import Feature, Point
from json_timeseries import JtsDocument, TimeSeries, TsRecord
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from CCRABDashboard.api_permissions import HasPrivateApiAccess

from .catalog_categories import group_catalog_platforms
from .models import (
    Multi_obs,
    Platform,
    PlatformSensorDisplay,
    PlatformSource,
    Sensor,
    SourceObservationMap,
    served_sensor_queryset,
)
from .serializers import (
    ObservationsRequestSerializer,
    PlatformConfigurationSerializer,
    PlatformSerializer,
    PlatformSourceConfigurationSerializer,
)

logger = logging.getLogger(__name__)


def get_client_ip(request):
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        # The header can contain a comma-separated list of IPs; the first is the client
        ip = x_forwarded_for.split(",")[0]
    else:
        # Fallback to direct remote address
        ip = request.META.get("REMOTE_ADDR")
    return ip


def request_log(request, api_id, level, message, **kwargs):
    client_ip = get_client_ip(request=request)
    log_message = f"Client IP: {client_ip} {api_id} {message}"
    if level == "DEBUG":
        logger.debug(log_message)
    elif level == "INFO":
        logger.info(log_message)
    elif level == "ERROR":
        logger.error(log_message)
    else:
        logger.info(log_message)


def _parse_bbox(bbox_str):
    """Parse bbox string "min_lon,min_lat,max_lon,max_lat" -> tuple of floats or None."""
    if not bbox_str:
        return None
    parts = bbox_str.split(",")
    if len(parts) != 4:
        return None
    try:
        min_lon, min_lat, max_lon, max_lat = map(float, parts)
        return (min_lon, min_lat, max_lon, max_lat)
    except ValueError:
        return None


class PlatformViewSet(APIView):
    """
    List / Retrieve platforms. Supports filtering the list by:
      - ?name=<partial_name>      (matches short_name or platform_handle)
      - ?bbox=min_lon,min_lat,max_lon,max_lat
    Returns platforms with a `sensors` attribute (populated by Prefetch).
    """

    def get(self, request):
        payload = _platform_collection_payload(request.query_params, request)
        return Response(payload)


def _platform_sensor_queryset(include_display_overrides=False):
    if include_display_overrides:
        sensor_qs = Sensor.objects.all()
    else:
        sensor_qs = served_sensor_queryset()

    sensor_qs = (
        sensor_qs.select_related(
            "m_type_id__m_scalar_type_id__obs_type_id",
            "m_type_id__m_scalar_type_id__uom_type_id",
        )
        .annotate(
            obs_standard_name=F(
                "m_type_id__m_scalar_type_id__obs_type_id__standard_name"
            ),
            obs_display_name=F("m_type_id__m_scalar_type_id__obs_type_id__display"),
            obs_definition=F("m_type_id__m_scalar_type_id__obs_type_id__definition"),
            info_url=F("m_type_id__m_scalar_type_id__obs_type_id__info_url"),
            uom_display=F("m_type_id__m_scalar_type_id__uom_type_id__display"),
            uom_standard_name=F(
                "m_type_id__m_scalar_type_id__uom_type_id__standard_name"
            ),
            uom_definition=F("m_type_id__m_scalar_type_id__uom_type_id__definition"),
        )
        .order_by("obs_standard_name")
    )

    if include_display_overrides:
        display_override = PlatformSensorDisplay.objects.filter(
            platform_id=OuterRef("platform_id"),
            sensor_id=OuterRef("pk"),
        ).values("display")[:1]
        sensor_qs = sensor_qs.annotate(
            display=Coalesce(
                Subquery(display_override, output_field=BooleanField()),
                Value(True),
                output_field=BooleanField(),
            )
        )

    return sensor_qs


def _served_sensor_ids_for_platform(platform_handle):
    """Return sensor IDs after applying source defaults and platform overrides."""
    return (
        _platform_sensor_queryset()
        .filter(
            platform_id__platform_handle=platform_handle,
        )
        .values("row_id")
    )


def _platform_queryset(include_sensor_display=False):
    qs = Platform.objects.all()
    sensor_qs = _platform_sensor_queryset(
        include_display_overrides=include_sensor_display,
    )
    qs = qs.prefetch_related(
        Prefetch("sensor_set", queryset=sensor_qs, to_attr="sensors"),
        "platform_images_set",
    )
    return qs


def _platform_collection_payload(query_params, request):
    qs = _platform_queryset()

    name = query_params.get("name", None)
    bbox = _parse_bbox(query_params.get("bbox"))
    if name:
        qs = qs.filter(Q(short_name__icontains=name))

    elif bbox:
        min_lon, min_lat, max_lon, max_lat = bbox
        qs = qs.filter(
            fixed_longitude__gte=min_lon,
            fixed_longitude__lte=max_lon,
            fixed_latitude__gte=min_lat,
            fixed_latitude__lte=max_lat,
        )

    platforms = list(qs)
    serialized = PlatformSerializer(
        platforms, many=True, context={"request": request}
    ).data
    return serialized


def _platform_detail_payload(
    query_params,
    request,
    short_name=None,
    include_sensor_display=False,
    serializer_class=PlatformSerializer,
):
    qs = _platform_queryset(include_sensor_display=include_sensor_display)

    if short_name:
        qs = qs.filter(Q(short_name__icontains=short_name))

    bbox = _parse_bbox(query_params.get("bbox"))
    if bbox:
        min_lon, min_lat, max_lon, max_lat = bbox
        qs = qs.filter(
            fixed_longitude__gte=min_lon,
            fixed_longitude__lte=max_lon,
            fixed_latitude__gte=min_lat,
            fixed_latitude__lte=max_lat,
        )

    platform_rows = list(qs[:1])
    if not platform_rows:
        raise Http404("Platform not found")

    platform = platform_rows[0]
    serialized = dict(serializer_class(platform, context={"request": request}).data)
    return platform, serialized


@api_view(["GET"])
def platform_collection_api(request):
    payload = _platform_collection_payload(request.query_params, request)
    return Response(payload)


@api_view(["GET"])
def platform_detail_api(request, short_name):
    _, payload = _platform_detail_payload(
        request.query_params, request, short_name=short_name
    )
    return Response(payload)


@api_view(["GET"])
@permission_classes([AllowAny])
def platform_configuration_api(request):
    """Return the same platform payload used to render the detail page."""
    short_name = request.query_params.get("short_name")
    if not short_name:
        return Response(
            {"short_name": ["This query parameter is required."]},
            status=status.HTTP_400_BAD_REQUEST,
        )

    _, payload = _platform_detail_payload(
        request.query_params,
        request,
        short_name=short_name,
        include_sensor_display=True,
        serializer_class=PlatformConfigurationSerializer,
    )
    return Response(payload)


def platform_collection_web_data(request):
    payload = _platform_collection_payload(request.GET, request)
    return JsonResponse(payload, safe=False)


def PlatformInfo(request, short_name=None):
    return render(
        request,
        "platform_info.html",
        {
            "short_name": short_name,
        },
    )


def _build_js_timeseries(queryset) -> dict[Any, Any]:
    platforms_docs = {}
    series_by_key = {}

    for obs_record in queryset:
        platform_handle = obs_record["platform_handle"]
        observation_name = obs_record["observation_name"]
        s_order = obs_record["s_order"]

        jts_document = platforms_docs.get(platform_handle, None)
        if jts_document is None:
            jts_document = JtsDocument()
            platforms_docs[platform_handle] = jts_document

        series_key = (
            platform_handle,
            observation_name,
            s_order,
        )

        data_ts = series_by_key.get(series_key)
        if data_ts is None:
            ident = f"{observation_name} {s_order}"
            data_ts = TimeSeries(
                identifier=ident,
                name=observation_name,
                units=obs_record["uom_display"] or obs_record["uom_standard_name"],
                data_type="NUMBER",
            )

            jts_document.series.append(data_ts)
            series_by_key[series_key] = data_ts

        data_ts.records.append(
            TsRecord(
                **{"timestamp": obs_record["m_date"], "value": obs_record["m_value"]}
            )
        )

    return platforms_docs


def _platforms_dataset_query(query_params, request, start_date=None, end_date=None):
    qs = _platform_queryset()

    name = query_params.get("name", None)
    bbox = _parse_bbox(query_params.get("bbox"))
    if name:
        qs = qs.filter(Q(short_name__icontains=name))

    elif bbox:
        min_lon, min_lat, max_lon, max_lat = bbox
        qs = qs.filter(
            fixed_longitude__gte=min_lon,
            fixed_longitude__lte=max_lon,
            fixed_latitude__gte=min_lat,
            fixed_latitude__lte=max_lat,
        )

    platforms = list(qs)

    platform_ids = [platform.row_id for platform in platforms]
    served_sensor_ids = (
        served_sensor_queryset()
        .filter(platform_id_id__in=platform_ids)
        .values("row_id")
    )

    platform_handles = [platform.platform_handle for platform in platforms]
    latest_rows = (
        Multi_obs.objects.filter(
            platform_handle__in=platform_handles,
            sensor_id__in=served_sensor_ids,
            m_date__isnull=False,
            m_value__isnull=False,
            m_date__gte=start_date,
            m_date__lte=end_date,
        )
        .annotate(
            observation_name=F(
                "sensor_id__m_type_id__m_scalar_type_id__obs_type_id__standard_name"
            ),
            uom_display=F(
                "sensor_id__m_type_id__m_scalar_type_id__uom_type_id__display"
            ),
            uom_standard_name=F(
                "sensor_id__m_type_id__m_scalar_type_id__uom_type_id__standard_name"
            ),
            s_order=F("sensor_id__s_order"),
        )
        .order_by(
            "platform_handle",
            "sensor_id_id",
            "-m_date",
            "-row_id",
        )
        .values(
            "platform_handle",
            "sensor_id_id",
            "observation_name",
            "s_order",
            "uom_display",
            "uom_standard_name",
            "m_value",
            "m_date",
        )
    )
    platforms_jts_docs = _build_js_timeseries(latest_rows)
    json_docs = {}
    for jts_document in platforms_jts_docs:
        doc = platforms_jts_docs[jts_document]
        json_docs[jts_document] = doc.toJSON()
    serialized = PlatformSerializer(
        platforms, many=True, context={"request": request}
    ).data

    return {"platform_recs": serialized, "platforms_jts_docs": json_docs}


def PlatformCatalog(request):
    _platform_collection_payload(request.GET, request)
    # Build a list of platform_handles to use to get the past 24 hours of data.
    end_date = datetime.now(tz=UTC)
    start_date = end_date - timedelta(days=1)
    platforms_datasets = _platforms_dataset_query(
        request.GET, request, start_date, end_date
    )
    platforms_datasets["platform_categories"] = group_catalog_platforms(
        platforms_datasets["platform_recs"]["features"]
    )

    return render(request, "platforms_catalog_base.html", platforms_datasets)


def PlatformMap(request):
    return render(request, "platforms_map.html")


"""
Internal system API
"""


@api_view(["GET"])
@permission_classes([IsAuthenticated, HasPrivateApiAccess])
def platform_source_configuration(request):

    request_log(request, "platform_source_configuration", "DEBUG", "")
    data_source_key = request.query_params.get("data_source", "purple_air")
    # Get the sensors we want a client to have access to display.

    observation_qs = (
        SourceObservationMap.objects.select_related(
            "sensor_id",
            "sensor_id__m_type_id",
            "sensor_id__m_type_id__m_scalar_type_id",
            "sensor_id__m_type_id__m_scalar_type_id__obs_type_id",
            "sensor_id__m_type_id__m_scalar_type_id__uom_type_id",
        )
        # .filter(active=1)
        .order_by("sensor_id__s_order", "source_obs")
    )

    sensor_qs = Sensor.objects.select_related(
        "m_type_id",
        "m_type_id__m_scalar_type_id",
        "m_type_id__m_scalar_type_id__obs_type_id",
        "m_type_id__m_scalar_type_id__uom_type_id",
    ).order_by("s_order")

    platform_sources = (
        PlatformSource.objects.select_related(
            "data_source_id", "platform_id", "platform_id__organization_id"
        )
        .prefetch_related(
            Prefetch(
                "sourceobservationmap_set",
                queryset=observation_qs,
                to_attr="observation_maps",
            ),
            Prefetch(
                "platform_id__sensor_set",
                queryset=sensor_qs,
                to_attr="sensors",
            ),
        )
        .filter(
            data_source_id__key=data_source_key,
            data_source_id__active=1,
            platform_id__active=1,
        )
        .order_by(
            "platform_id__organization_id__row_id",
            "platform_id__platform_handle",
        )
    )
    platform_sources = list(platform_sources)
    serialized_platforms = PlatformSourceConfigurationSerializer(
        platform_sources,
        many=True,
    ).data

    config = {"organizations": []}
    org_ndx = {}
    for platform_source, platform_payload in zip(
        platform_sources, serialized_platforms, strict=False
    ):
        organization = platform_source.platform_id.organization_id
        org_id = organization.row_id
        # org_exists = [org_ndx for org_nfo in config["organizations"] if org_nfo["org_id"] == org_id]
        if len(org_ndx) == 0 or org_id not in org_ndx:
            # if org_id not in config["organizations"]:
            config["organizations"].append(
                {
                    "org_id": org_id,
                    "short_name": organization.short_name,
                    "long_name": organization.long_name,
                    "platforms": [],
                }
            )
            org_ndx[org_id] = len(config["organizations"]) - 1
        ndx = org_ndx[org_id]
        config["organizations"][ndx]["platforms"].append(platform_payload)

    return Response(config)


@api_view(["GET"])
@permission_classes([AllowAny])
def platform_configuration(request):

    request_log(request, "platform_configuration", "DEBUG", "")
    data_source_key = request.query_params.get("data_source", "purple_air")
    # Get the sensors we want a client to have access to display.

    served_sensors = served_sensor_queryset()
    served_sensor_ids = served_sensors.values("row_id")

    observation_qs = (
        SourceObservationMap.objects.filter(sensor_id__in=served_sensor_ids)
        .select_related(
            "sensor_id",
            "sensor_id__m_type_id",
            "sensor_id__m_type_id__m_scalar_type_id",
            "sensor_id__m_type_id__m_scalar_type_id__obs_type_id",
            "sensor_id__m_type_id__m_scalar_type_id__uom_type_id",
        )
        # .filter(active=1)
        .order_by("sensor_id__s_order", "source_obs")
    )

    sensor_qs = Sensor.objects.select_related(
        "m_type_id",
        "m_type_id__m_scalar_type_id",
        "m_type_id__m_scalar_type_id__obs_type_id",
        "m_type_id__m_scalar_type_id__uom_type_id",
    ).order_by("s_order")

    platform_sources = (
        PlatformSource.objects.select_related(
            "data_source_id", "platform_id", "platform_id__organization_id"
        )
        .prefetch_related(
            Prefetch(
                "sourceobservationmap_set",
                queryset=observation_qs,
                to_attr="observation_maps",
            ),
            Prefetch(
                "platform_id__sensor_set",
                queryset=sensor_qs,
                to_attr="sensors",
            ),
        )
        .filter(
            data_source_id__key=data_source_key,
            data_source_id__active=1,
            platform_id__active=1,
        )
        .order_by(
            "platform_id__organization_id__row_id",
            "platform_id__platform_handle",
        )
    )
    platform_sources = list(platform_sources)
    serialized_platforms = PlatformSourceConfigurationSerializer(
        platform_sources,
        many=True,
    ).data

    config = {"organizations": []}
    org_ndx = {}
    for platform_source, platform_payload in zip(
        platform_sources, serialized_platforms, strict=False
    ):
        organization = platform_source.platform_id.organization_id
        org_id = organization.row_id
        # org_exists = [org_ndx for org_nfo in config["organizations"] if org_nfo["org_id"] == org_id]
        if len(org_ndx) == 0 or org_id not in org_ndx:
            # if org_id not in config["organizations"]:
            config["organizations"].append(
                {
                    "org_id": org_id,
                    "short_name": organization.short_name,
                    "long_name": organization.long_name,
                    "platforms": [],
                }
            )
            org_ndx[org_id] = len(config["organizations"]) - 1
        ndx = org_ndx[org_id]
        config["organizations"][ndx]["platforms"].append(platform_payload)

    return Response(config)


@api_view(["GET"])
@permission_classes([AllowAny])
def platform_data_request(request):
    request_log(request, "platform_data_request", "DEBUG", "")
    serializer = ObservationsRequestSerializer(data=request.query_params)

    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    validated_data = serializer.validated_data

    platform_handle = validated_data["platform_handle"]
    start_date = validated_data["start_date"]
    end_date = validated_data["end_date"]
    observations = validated_data["observations"]
    observation_filter = Q()
    for observation_name, s_order in observations:
        observation_filter |= Q(
            sensor_id__m_type_id__m_scalar_type_id__obs_type_id__standard_name=observation_name,
            sensor_id__s_order=s_order,
        )
    # Get the platform metadata
    platform_qs = Platform.objects.filter(platform_handle=platform_handle).values(
        "fixed_longitude", "fixed_latitude"
    )

    if len(platform_qs):
        queryset = (
            Multi_obs.objects.filter(
                observation_filter,
                m_date__gte=start_date,
                m_date__lte=end_date,
                platform_handle=platform_handle,
                sensor_id__in=_served_sensor_ids_for_platform(platform_handle),
            )
            .annotate(
                observation_name=F(
                    "sensor_id__m_type_id__m_scalar_type_id__obs_type_id__standard_name"
                ),
                obs_display_name=F(
                    "sensor_id__m_type_id__m_scalar_type_id__obs_type_id__display"
                ),
                uom_display=F(
                    "sensor_id__m_type_id__m_scalar_type_id__uom_type_id__display"
                ),
                uom_standard_name=F(
                    "sensor_id__m_type_id__m_scalar_type_id__uom_type_id__standard_name"
                ),
                s_order=F("sensor_id__s_order"),
            )
            .order_by("m_date", "observation_name", "s_order")
            .values(
                "m_date",
                "m_value",
                "m_lon",
                "m_lat",
                "platform_handle",
                "observation_name",
                "obs_display_name",
                "uom_display",
                "uom_standard_name",
                "s_order",
            )
        )
        jts_document = JtsDocument()
        current_obs_type = None
        for row in queryset:
            ident = f"{row['observation_name']} {row['s_order']}"
            if current_obs_type != ident:
                data_ts = next(
                    (ts for ts in jts_document.series if ts.identifier == ident), None
                )
                if data_ts is None:
                    data_ts = TimeSeries(
                        identifier=ident,
                        name=row["obs_display_name"] or row["observation_name"],
                        units=row["uom_display"] or row["uom_standard_name"],
                        data_type="NUMBER",
                    )
                    jts_document.series.append(data_ts)
                current_obs_type = ident
            data_ts.records.append(
                TsRecord(**{"timestamp": row["m_date"], "value": row["m_value"]})
            )
        feature_rec = Feature(
            geometry=Point(
                (platform_qs[0]["fixed_longitude"], platform_qs[0]["fixed_latitude"])
            ),
            properties={
                "platform_handle": platform_handle,
                "start_date": start_date.strftime("%Y-%m-%dT%H:%M:%S"),
                "end_date": end_date.strftime("%Y-%m-%dT%H:%M:%S"),
                "timeseries": jts_document.toJSON()
                if len(jts_document.series) > 0
                else [],
            },
        )
        return Response(feature_rec)
    else:
        msg = f"{platform_handle} not available."
        return Response(
            {"platform_handle": [msg]},
            status=status.HTTP_400_BAD_REQUEST,
        )
