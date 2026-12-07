"""Local public-safety inputs; these sources never trigger network downloads."""

PORTAL_DATE = "%m/%d/%Y %I:%M:%S %p"
CALL_DATE = "%m/%d/%Y %H.%M.%S"

DATASETS = {
    "crimes": dict(directory="crimes", identifier="ID", date="Date", district="District",
                   category="Primary Type", longitude="Longitude", latitude="Latitude", date_format=PORTAL_DATE,
                   unit="reported crime record; cases can contain multiple records"),
    "calls_for_service": dict(directory="CANA_cfs", identifier="EventNumber", date="CallEntered", district="District",
                             category="InitialEventType", longitude="XCoord", latitude="YCoord", date_format=CALL_DATE,
                             unit="released call/unit record; repeated event IDs retained"),
    "shotspotter_alerts": dict(directory="sst_alerts", identifier="UNIQUE_ID", date="DATE", district="DISTRICT",
                              category="INCIDENT_TYPE_DESCRIPTION", longitude="LONGITUDE", latitude="LATITUDE", date_format=PORTAL_DATE,
                              unit="acoustic alert, not a confirmed shooting"),
    "shooting_homicide_victims": dict(directory="shooting_and_homicide_victims", identifier="UNIQUE_ID", date="DATE", district="DISTRICT",
                                     category="VICTIMIZATION_PRIMARY", longitude="LONGITUDE", latitude="LATITUDE", date_format=PORTAL_DATE,
                                     latest_snapshot=True, unit="victim record; multiple victims can share a case"),
    "crime_arrests": dict(directory="arrests", identifier="CB_NO", date="ARREST DATE", date_format=PORTAL_DATE,
                          unit="public arrest record; all charges retained; no location inferred"),
}


def registry():
    return [dict(name=name, kind="local_csv", profile="local", organization="User-supplied exports from another repository",
                 observation_unit=spec["unit"], known_coverage="Supplied snapshots only; measured coverage in metadata/crime/latest.json",
                 geography="Source-reported Chicago records; locations not parcel-level evidence",
                 expected_keys=[spec["identifier"]] if name != "calls_for_service" else [],
                 download_method="infill crime import / prepare; local files only")
            for name, spec in DATASETS.items()]
