"""ORM models.

Importing this package registers every table on `Base.metadata`, which is
what Alembic autogenerate and the test fixtures rely on.
"""

from secretaria.models.agenda import Agenda
from secretaria.models.analytics_event import AnalyticsEvent
from secretaria.models.appointment import (
    LIVE_APPOINTMENT_STATUSES,
    TERMINAL_APPOINTMENT_STATUSES,
    Appointment,
    AppointmentStatus,
    is_live_status,
)
from secretaria.models.appointment_charge import AppointmentBillingState, AppointmentCharge
from secretaria.models.appointment_reminder import AppointmentReminder
from secretaria.models.booking_hold import BookingHold
from secretaria.models.calendar_event import CalendarEvent
from secretaria.models.clinic_payment_account import ClinicPaymentAccount
from secretaria.models.consent_event import ConsentEvent
from secretaria.models.context_source import ContextSource
from secretaria.models.conversation import Conversation, FlowState, HandoverState
from secretaria.models.conversation_pii_token_map import ConversationPiiTokenMap
from secretaria.models.deposit_adjustment import DepositAdjustment
from secretaria.models.deposit_release_offer import DepositReleaseEmail, DepositReleaseOffer
from secretaria.models.insurance import (
    INSURANCE_MECHANISMS,
    INSURANCE_MODES,
    InsuranceCatalog,
    InsuranceCatalogUnmatched,
    ProfessionalInsurancePlan,
    TenantInsurancePlan,
)
from secretaria.models.insurance_acceptance_exception import InsuranceAcceptanceException
from secretaria.models.insurance_plan_order import InsurancePlanOrder
from secretaria.models.message import Message, MessageDirection, MessageSender
from secretaria.models.patient import Patient
from secretaria.models.patient_payment_customer import PatientPaymentCustomer
from secretaria.models.payment_attention_item import PaymentAttentionItem
from secretaria.models.payment_webhook_event import PaymentWebhookEvent
from secretaria.models.pix_deposit import PixDeposit, PixDepositStatus
from secretaria.models.portal_orphaned_media import PortalOrphanedMedia
from secretaria.models.portal_visit_merge import PortalVisitMerge
from secretaria.models.processed_asaas_event import ProcessedAsaasEvent
from secretaria.models.processed_event import ProcessedEvent
from secretaria.models.professional import Professional
from secretaria.models.professional_credentials import ProfessionalCredentials
from secretaria.models.professional_edit_notice import ProfessionalEditNotice
from secretaria.models.professional_service_unit import ProfessionalServiceUnit
from secretaria.models.professional_service_unit_terms import ProfessionalServiceUnitTerms
from secretaria.models.professional_unit import ProfessionalUnit
from secretaria.models.rebooking_decline import RebookingDecline
from secretaria.models.service import Service
from secretaria.models.tenant import Tenant
from secretaria.models.tenant_credentials import TenantCredentials
from secretaria.models.unit import Unit
from secretaria.models.whatsapp_connection_attempt import WhatsAppConnectionAttempt

__all__ = [
    "LIVE_APPOINTMENT_STATUSES",
    "TERMINAL_APPOINTMENT_STATUSES",
    "INSURANCE_MECHANISMS",
    "INSURANCE_MODES",
    "Agenda",
    "AnalyticsEvent",
    "Appointment",
    "AppointmentBillingState",
    "AppointmentCharge",
    "AppointmentStatus",
    "AppointmentReminder",
    "BookingHold",
    "ClinicPaymentAccount",
    "CalendarEvent",
    "is_live_status",
    "ConsentEvent",
    "ContextSource",
    "DepositAdjustment",
    "DepositReleaseEmail",
    "DepositReleaseOffer",
    "Conversation",
    "ConversationPiiTokenMap",
    "FlowState",
    "HandoverState",
    "InsuranceAcceptanceException",
    "InsuranceCatalog",
    "InsuranceCatalogUnmatched",
    "InsurancePlanOrder",
    "Message",
    "MessageDirection",
    "MessageSender",
    "Patient",
    "PatientPaymentCustomer",
    "PaymentAttentionItem",
    "PaymentWebhookEvent",
    "PixDeposit",
    "PortalOrphanedMedia",
    "PortalVisitMerge",
    "PixDepositStatus",
    "ProcessedAsaasEvent",
    "ProcessedEvent",
    "Professional",
    "ProfessionalEditNotice",
    "RebookingDecline",
    "ProfessionalCredentials",
    "ProfessionalInsurancePlan",
    "ProfessionalServiceUnit",
    "ProfessionalServiceUnitTerms",
    "ProfessionalUnit",
    "Service",
    "Tenant",
    "TenantCredentials",
    "TenantInsurancePlan",
    "Unit",
    "WhatsAppConnectionAttempt",
]
