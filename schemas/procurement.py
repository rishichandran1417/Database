from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field

SourcingMode = Literal["production", "prefer_verified", "include_demo"]


class ProcurementRecommendationCreate(BaseModel):
    part_id: int
    recommended_quantity: int = Field(..., ge=0)
    unit_cost: float = Field(..., ge=0.0)
    estimated_cost: Optional[float] = None
    priority: Literal["Critical", "High", "Medium", "Low"] = "High"
    reason: Optional[str] = None
    model_name: str = "PuLP-Procurement-Optimizer"


class ProcurementRecommendationBatchCreate(BaseModel):
    recommendations: List[ProcurementRecommendationCreate]


class ProcurementRecommendationResponse(BaseModel):
    id: int
    part_id: int
    part_name: Optional[str] = None
    part_number: Optional[str] = None
    sku: Optional[str] = None
    part: Optional[str] = None  # frontend alias
    category: Optional[str] = None
    recommended_quantity: int
    quantity: Optional[int] = None  # frontend alias
    unit_cost: float
    unit_price: Optional[float] = None  # frontend alias
    estimated_cost: float
    total_cost: Optional[float] = None  # frontend alias
    priority: str
    reason: Optional[str] = None
    model_name: str
    primary_supplier: Optional[str] = None
    supplier: Optional[str] = None  # frontend alias
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PuLPOptimizationInputItem(BaseModel):
    part_id: int
    part_number: Optional[str] = None
    sku: str
    part_name: Optional[str] = None
    name: str
    category: str
    criticality: str
    current_inventory: int
    reorder_point: int
    safety_stock: int
    max_stock: int
    forecast_demand: float
    vendor_id: Optional[Union[int, str]] = None
    supplier_id: Optional[Union[int, str]] = None
    vendor_code: Optional[str] = None
    vendor_name: Optional[str] = None
    supplier_name: Optional[str] = None
    supplier_unit_cost: float
    lead_time_days: int
    minimum_order_quantity: int
    supplier_type: str = "synthetic"
    is_synthetic: bool = True
    verification_status: str = "synthetic_demo"
    offer_source: str = "historical_po_synthetic"
    offer_eligible: bool = True

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class ExcludedSupplierInfo(BaseModel):
    vendor_id: Union[int, str]
    vendor_code: Optional[str] = None
    vendor_name: str
    supplier_type: str
    is_synthetic: bool
    exclusion_reason: str


class PuLPOptimizationInputResponse(BaseModel):
    depot: str
    generated_at: datetime
    sourcing_mode: SourcingMode = "include_demo"
    verified_offers_count: int = 0
    synthetic_offers_count: int = 0
    excluded_suppliers_count: int = 0
    excluded_suppliers: List[ExcludedSupplierInfo] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    items: List[PuLPOptimizationInputItem]


class ProcurementOptimizationRequest(BaseModel):
    total_budget: Optional[float] = Field(None, ge=0.0, description="Optional total procurement budget cap in INR")
    parts_filter: Optional[List[int]] = Field(None, description="Optional list of specific part_ids to optimize")
    target_service_level: Optional[float] = Field(0.95, ge=0.5, le=1.0)
    sourcing_mode: SourcingMode = Field("include_demo", description="Supplier sourcing mode: production, prefer_verified, or include_demo")


class OptimizedOrderItem(BaseModel):
    part_id: int
    part_number: Optional[str] = None
    part_name: str
    category: Optional[str] = "General"
    criticality: Optional[str] = "Standard"
    current_inventory: int = 0
    safety_stock: int = 0
    reorder_point: int = 0
    forecast_demand: float = 0.0
    recommended_order_quantity: Optional[int] = None
    recommended_quantity: Optional[int] = None
    quantity: Optional[int] = None
    unit_cost: Optional[float] = None
    unit_price: Optional[float] = None
    total_cost: float = 0.0
    supplier_id: Optional[Union[int, str]] = None
    supplier_name: Optional[str] = None
    supplier: Optional[str] = None
    lead_time_days: int = 7
    minimum_order_quantity: int = 1
    priority: str = "Medium"
    reason: str = ""

    model_config = ConfigDict(extra="allow")


class ProcurementOptimizationResponse(BaseModel):
    status: str = "optimal"
    message: Optional[str] = None
    optimization_engine: str = "PuLP MILP (HiGHS)"
    solver_status: Optional[str] = None
    sourcing_mode: Optional[SourcingMode] = None
    generated_at: str
    total_parts_analyzed: int = 0
    eligible_parts_count: int = 0
    excluded_parts_count: int = 0
    funded_parts_count: int = 0
    unfunded_parts_count: int = 0
    total_parts_to_order: int = 0
    total_recommended_spend: float = 0.0
    budget_cap: Optional[float] = None
    remaining_budget: Optional[float] = None
    budget_utilization_pct: Optional[float] = None
    budget_required_for_full_coverage: Optional[float] = None
    excluded_suppliers: List[ExcludedSupplierInfo] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    unfunded_parts: List[Dict[str, Any]] = Field(default_factory=list)
    recommendations: List[Dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")
