from dataclasses import dataclass, field, asdict
from typing import Optional, List


@dataclass
class ThreatItem:
    id: Optional[str]
    type: str
    title: str
    explanation: str
    distance_km: Optional[int]
    advisory: bool
    heading: Optional[int]
    direction_name: Optional[str]
    direction_arrow: Optional[str]
    relative_dir_name: Optional[str]
    relative_dir_arrow: Optional[str]
    is_towards_user: bool
    confidence: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    count: int = 1
    uncertainty_km: Optional[float] = None
    source_count: int = 0
    position_quality: Optional[str] = None
    presumptive_course: bool = False
    area_only: bool = False
    status: str = "active"
    eta_min: Optional[int] = None
    eta_range: Optional[str] = None
    speed_kmh: Optional[float] = None
    course_source: Optional[str] = None
    updated_at: Optional[str] = None
    confirmed_at: Optional[str] = None
    trail: List[dict] = field(default_factory=list)
    region: str = ""
    locality: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ThreatItem":
        return cls(
            id=data.get("id"),
            type=data.get("type", "unknown"),
            title=data.get("title", "Повітряна ціль"),
            explanation=data.get("explanation", ""),
            distance_km=data.get("distance_km"),
            advisory=bool(data.get("advisory", False)),
            heading=data.get("heading"),
            direction_name=data.get("direction_name"),
            direction_arrow=data.get("direction_arrow"),
            relative_dir_name=data.get("relative_dir_name"),
            relative_dir_arrow=data.get("relative_dir_arrow"),
            is_towards_user=bool(data.get("is_towards_user", False)),
            confidence=data.get("confidence"),
            lat=data.get("lat"),
            lon=data.get("lon"),
            count=int(data.get("count") or 1),
            uncertainty_km=data.get("uncertainty_km"),
            source_count=int(data.get("source_count") or 0),
            position_quality=data.get("position_quality"),
            presumptive_course=bool(data.get("presumptive_course", False)),
            area_only=bool(data.get("area_only", False)),
            status=str(data.get("status") or "active"),
            eta_min=data.get("eta_min"),
            eta_range=data.get("eta_range"),
            speed_kmh=data.get("speed_kmh"),
            course_source=data.get("course_source"),
            updated_at=data.get("updated_at"),
            confirmed_at=data.get("confirmed_at"),
            trail=list(data.get("trail") or []),
            region=str(data.get("region") or ""),
            locality=str(data.get("locality") or ""),
        )


@dataclass
class AlertStateData:
    active: bool
    level: str
    reasons: List[str]
    since: Optional[str]
    matched_names: List[str]
    nearby_threats: List[ThreatItem] = field(default_factory=list)
    all_nearby_threats: List[ThreatItem] = field(default_factory=list)
    is_dorozvidka: bool = False
    alert_type: str = "AIR"
    alert_levels: List[dict] = field(default_factory=list)
    official_reasons: List[str] = field(default_factory=list)
    sources_active: List[str] = field(default_factory=list)
    source_agreement: str = "clear"  # consensus | official_only | neptun_only | anomaly | clear
    uav_radius_km: int = 110
    missile_radius_km: int = 180

    def to_dict(self) -> dict:
        return {
            "active": self.active,
            "level": self.level,
            "reasons": self.reasons,
            "since": self.since,
            "matched_names": self.matched_names,
            "nearby_threats": [t.to_dict() if isinstance(t, ThreatItem) else t for t in self.nearby_threats],
            "all_nearby_threats": [t.to_dict() if isinstance(t, ThreatItem) else t for t in self.all_nearby_threats],
            "is_dorozvidka": self.is_dorozvidka,
            "alert_type": self.alert_type,
            "alert_levels": self.alert_levels,
            "official_reasons": self.official_reasons,
            "sources_active": self.sources_active,
            "source_agreement": self.source_agreement,
            "uav_radius_km": self.uav_radius_km,
            "missile_radius_km": self.missile_radius_km,
        }


UKRAINE_OBLASTS = [
    "м. Київ",
    "Київська область",
    "Вінницька область",
    "Волинська область",
    "Дніпропетровська область",
    "Донецька область",
    "Житомирська область",
    "Закарпатська область",
    "Запорізька область",
    "Івано-Франківська область",
    "Кіровоградська область",
    "Луганська область",
    "Львівська область",
    "Миколаївська область",
    "Одеська область",
    "Полтавська область",
    "Рівненська область",
    "Сумська область",
    "Тернопільська область",
    "Харківська область",
    "Херсонська область",
    "Хмельницька область",
    "Черкаська область",
    "Чернівецька область",
    "Чернігівська область",
    "Автономна Республіка Крим",
]
