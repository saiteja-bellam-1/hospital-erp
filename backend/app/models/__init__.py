from .user import User, UserRole, UserPermission
from .doctor_availability import (
    DoctorAvailability,
    DoctorSpecialSchedule,
    DoctorAvailabilityStatus,
)
from .hospital import Hospital, HospitalModule
from .patient import Patient, PatientContact, PatientMedicalHistory
from .lab import LabTest, LabTestCategory, LabReport, LabReportTemplate, PatientLabOrder
from .pharmacy import Medicine, MedicineCategory, Prescription, PrescriptionItem, PharmacyInventory
from .billing import Bill, BillItem, PaymentMethod, Payment, ServicePayment
from .ehr import Consultation, Diagnosis, TreatmentPlan, MedicalNote
from .outpatient import Appointment, OutpatientVisit
from .inpatient import Admission, RoomManagement, DischargeRecord
from .settlement import Settlement, SettlementConfig
from .expense import FrontDeskExpense  # noqa: F401
from .certificate import IssuedCertificate  # noqa: F401
from .system import SystemModule, SystemSettings
from .physiotherapy import (  # noqa: F401 — register physio mappers with Base
    PhysioService,
    PhysioPackageTemplate,
    PhysioPatientPackage,
    PhysioPackageLedger,
    PhysioTherapistAvailability,
    PhysioTherapistSpecialSchedule,
    PhysioAppointment,
    PhysioDocument,
)

__all__ = [
    "User", "UserRole", "UserPermission",
    "DoctorAvailability", "DoctorSpecialSchedule", "DoctorAvailabilityStatus",
    "Hospital", "HospitalModule",
    "Patient", "PatientContact", "PatientMedicalHistory",
    "LabTest", "LabTestCategory", "LabReport", "LabReportTemplate", "PatientLabOrder",
    "Medicine", "MedicineCategory", "Prescription", "PrescriptionItem", "PharmacyInventory",
    "Bill", "BillItem", "PaymentMethod", "Payment", "ServicePayment",
    "Consultation", "Diagnosis", "TreatmentPlan", "MedicalNote",
    "Appointment", "OutpatientVisit",
    "Admission", "RoomManagement", "DischargeRecord",
    "Settlement", "SettlementConfig",
    "SystemModule", "SystemSettings",
]
