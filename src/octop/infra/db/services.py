"""Database services — RepoBundle and SharedServices DI container."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.config import OctopConfig
from octop.infra.crypto.sealed_repos import (
    SealedBackendRepo,
    SealedProviderRepo,
    SealedVoiceProviderRepo,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.app_access import AppAccessRequestRepo
from octop.infra.db.repos.app_access_codes import AppAccessCodeRepo
from octop.infra.db.repos.app_bindings import LightAppBindingRepo
from octop.infra.db.repos.app_budget import AppBudgetRepo
from octop.infra.db.repos.app_events import AppEventRepo
from octop.infra.db.repos.app_ingress import LightAppIngressRepo
from octop.infra.db.repos.app_join_codes import AppJoinCodeRepo
from octop.infra.db.repos.app_member_invites import AppMemberInviteRepo
from octop.infra.db.repos.app_schedules import LightAppScheduleRepo
from octop.infra.db.repos.app_service_operations import LightAppServiceOperationRepo
from octop.infra.db.repos.app_services import LightAppServiceRepo
from octop.infra.db.repos.app_sessions import AppSessionRepo
from octop.infra.db.repos.app_setup_plans import AppSetupPlanRepo
from octop.infra.db.repos.app_tasks import AppTaskRepo
from octop.infra.db.repos.app_webhooks import LightAppWebhookRepo
from octop.infra.db.repos.apps import LightAppRepo
from octop.infra.db.repos.audit import AuditRepo
from octop.infra.db.repos.auth_challenges import AuthChallengeRepo
from octop.infra.db.repos.autonomy_policy import AutonomyPolicyRepo
from octop.infra.db.repos.backends import BackendRepo
from octop.infra.db.repos.boards import LightAppBoardRepo
from octop.infra.db.repos.bridge_connections import BridgeConnectionRepo
from octop.infra.db.repos.care_push import CarePushRepo
from octop.infra.db.repos.channel_identities import (
    ChannelBindCodeRepo,
    ChannelIdentityRepo,
)
from octop.infra.db.repos.channel_link_codes import ChannelLinkCodeRepo
from octop.infra.db.repos.channels import ChannelRepo
from octop.infra.db.repos.connector_cli_state import ConnectorCliStateRepo
from octop.infra.db.repos.connectors import ConnectorRepo
from octop.infra.db.repos.control_files import ControlFileRepo
from octop.infra.db.repos.cron import CronJobRepo
from octop.infra.db.repos.cron_runs import CronRunRepo
from octop.infra.db.repos.external_deliveries import ExternalDeliveryRepo
from octop.infra.db.repos.external_events import ExternalEventRepo
from octop.infra.db.repos.external_sources import ExternalSourceRepo
from octop.infra.db.repos.external_subscriptions import ExternalSubscriptionRepo
from octop.infra.db.repos.goal_deliverables import GoalDeliverableRepo
from octop.infra.db.repos.hitl import HitlPendingRepo as TeamHitlPendingRepo
from octop.infra.db.repos.hitl_pending import HitlPendingRepo
from octop.infra.db.repos.invites import InviteRepo
from octop.infra.db.repos.knowledge import KnowledgeRepo
from octop.infra.db.repos.market_experts import MarketExpertRepo
from octop.infra.db.repos.notifications import NotificationRepo
from octop.infra.db.repos.proactive_care_config import ProactiveCareConfigRepo
from octop.infra.db.repos.profile_avatars import ProfileAvatarRepo
from octop.infra.db.repos.providers import ProviderRepo
from octop.infra.db.repos.published_experts import PublishedExpertRepo
from octop.infra.db.repos.quotas import QuotaRepo
from octop.infra.db.repos.realtime import RealtimeFrameRepo
from octop.infra.db.repos.resource_group_grants import ResourceGroupGrantRepo
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.sessions import SessionRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.skill_packages import SkillPackageRepo
from octop.infra.db.repos.sso import SsoRepo
from octop.infra.db.repos.team_decisions import TeamDecisionRepo
from octop.infra.db.repos.team_events import TeamEventRepo
from octop.infra.db.repos.team_goals import TeamGoalRepo
from octop.infra.db.repos.team_runtime import TeamRuntimeRepo
from octop.infra.db.repos.team_task_deps import TeamTaskDepsRepo
from octop.infra.db.repos.team_task_reviews import TeamTaskReviewRepo
from octop.infra.db.repos.team_tasks import TeamTaskRepo
from octop.infra.db.repos.team_waits import TeamWaitRepo
from octop.infra.db.repos.thread_messages import ThreadMessageRepo
from octop.infra.db.repos.thread_shares import ThreadShareRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.token_quota import TokenQuotaRepo
from octop.infra.db.repos.trajectory_events import TrajectoryEventRepo
from octop.infra.db.repos.upload_sessions import UploadSessionRepo
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.user_group_members import UserGroupMemberRepo
from octop.infra.db.repos.user_groups import UserGroupRepo
from octop.infra.db.repos.user_policies import UserPolicyRepo
from octop.infra.db.repos.user_recovery_codes import UserRecoveryCodeRepo
from octop.infra.db.repos.user_totp import UserTotpRepo
from octop.infra.db.repos.user_webauthn import UserWebauthnRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.repos.voice_providers import VoiceProviderRepo
from octop.infra.utils.paths import PathLayout


@dataclass(frozen=True)
class RepoBundle:
    db: DatabasePool

    user_repo: UserRepo
    user_policy_repo: UserPolicyRepo
    invite_repo: InviteRepo
    agent_repo: AgentRepo
    provider_repo: SealedProviderRepo
    channel_repo: ChannelRepo
    channel_identity_repo: ChannelIdentityRepo
    channel_bind_code_repo: ChannelBindCodeRepo
    channel_link_code_repo: ChannelLinkCodeRepo
    cron_repo: CronJobRepo
    cron_run_repo: CronRunRepo
    hitl_pending_repo: HitlPendingRepo
    session_repo: SessionRepo
    thread_repo: ThreadRepo
    thread_message_repo: ThreadMessageRepo
    thread_share_repo: ThreadShareRepo
    trajectory_event_repo: TrajectoryEventRepo
    secret_repo: SecretRepo
    audit_repo: AuditRepo
    usage_repo: UsageRepo
    settings_repo: SettingsRepo
    storage_backend_repo: SealedBackendRepo
    bridge_connection_repo: BridgeConnectionRepo
    connector_repo: ConnectorRepo
    connector_cli_state_repo: ConnectorCliStateRepo
    skill_package_repo: SkillPackageRepo
    published_expert_repo: PublishedExpertRepo
    market_expert_repo: MarketExpertRepo
    knowledge_repo: KnowledgeRepo
    notification_repo: NotificationRepo
    light_app_repo: LightAppRepo
    light_app_board_repo: LightAppBoardRepo
    app_access_repo: AppAccessRequestRepo
    app_access_code_repo: AppAccessCodeRepo
    app_member_invite_repo: AppMemberInviteRepo
    app_join_code_repo: AppJoinCodeRepo
    app_session_repo: AppSessionRepo
    app_binding_repo: LightAppBindingRepo
    app_service_repo: LightAppServiceRepo
    app_service_operation_repo: LightAppServiceOperationRepo
    app_event_repo: AppEventRepo
    app_ingress_repo: LightAppIngressRepo
    app_webhook_repo: LightAppWebhookRepo
    app_schedule_repo: LightAppScheduleRepo
    app_setup_plan_repo: AppSetupPlanRepo
    app_task_repo: AppTaskRepo
    voice_provider_repo: SealedVoiceProviderRepo
    care_push_repo: CarePushRepo
    proactive_care_config_repo: ProactiveCareConfigRepo
    autonomy_policy_repo: AutonomyPolicyRepo
    sso_repo: SsoRepo
    team_goal_repo: TeamGoalRepo
    goal_deliverable_repo: GoalDeliverableRepo
    team_task_repo: TeamTaskRepo
    team_runtime_repo: TeamRuntimeRepo
    team_event_repo: TeamEventRepo
    team_decision_repo: TeamDecisionRepo
    team_wait_repo: TeamWaitRepo
    team_task_deps_repo: TeamTaskDepsRepo
    team_task_review_repo: TeamTaskReviewRepo
    hitl_repo: TeamHitlPendingRepo
    external_source_repo: ExternalSourceRepo
    external_subscription_repo: ExternalSubscriptionRepo
    external_event_repo: ExternalEventRepo
    external_delivery_repo: ExternalDeliveryRepo
    user_group_repo: UserGroupRepo
    user_group_member_repo: UserGroupMemberRepo
    resource_group_grant_repo: ResourceGroupGrantRepo
    user_totp_repo: UserTotpRepo
    user_webauthn_repo: UserWebauthnRepo
    user_recovery_code_repo: UserRecoveryCodeRepo
    auth_challenge_repo: AuthChallengeRepo
    profile_avatar_repo: ProfileAvatarRepo
    control_file_repo: ControlFileRepo
    quota_repo: QuotaRepo
    realtime_frame_repo: RealtimeFrameRepo
    token_quota_repo: TokenQuotaRepo
    app_budget_repo: AppBudgetRepo
    upload_session_repo: UploadSessionRepo

    @classmethod
    def from_pool(cls, db: DatabasePool) -> RepoBundle:
        secret_repo = SecretRepo(db)
        return cls(
            db=db,
            user_repo=UserRepo(db),
            user_policy_repo=UserPolicyRepo(db),
            invite_repo=InviteRepo(db),
            agent_repo=AgentRepo(db),
            provider_repo=SealedProviderRepo(ProviderRepo(db), secret_repo),
            channel_repo=ChannelRepo(db),
            channel_identity_repo=ChannelIdentityRepo(db),
            channel_bind_code_repo=ChannelBindCodeRepo(db),
            channel_link_code_repo=ChannelLinkCodeRepo(db),
            cron_repo=CronJobRepo(db),
            cron_run_repo=CronRunRepo(db),
            hitl_pending_repo=HitlPendingRepo(db),
            session_repo=SessionRepo(db),
            thread_repo=ThreadRepo(db),
            thread_message_repo=ThreadMessageRepo(db),
            thread_share_repo=ThreadShareRepo(db),
            trajectory_event_repo=TrajectoryEventRepo(db),
            secret_repo=secret_repo,
            audit_repo=AuditRepo(db),
            usage_repo=UsageRepo(db),
            settings_repo=SettingsRepo(db),
            storage_backend_repo=SealedBackendRepo(BackendRepo(db), secret_repo),
            bridge_connection_repo=BridgeConnectionRepo(db),
            connector_repo=ConnectorRepo(db),
            connector_cli_state_repo=ConnectorCliStateRepo(db),
            skill_package_repo=SkillPackageRepo(db),
            published_expert_repo=PublishedExpertRepo(db),
            market_expert_repo=MarketExpertRepo(db),
            knowledge_repo=KnowledgeRepo(db),
            notification_repo=NotificationRepo(db),
            light_app_repo=LightAppRepo(db),
            light_app_board_repo=LightAppBoardRepo(db),
            app_access_repo=AppAccessRequestRepo(db),
            app_access_code_repo=AppAccessCodeRepo(db),
            app_member_invite_repo=AppMemberInviteRepo(db),
            app_join_code_repo=AppJoinCodeRepo(db),
            app_session_repo=AppSessionRepo(db),
            app_binding_repo=LightAppBindingRepo(db),
            app_service_repo=LightAppServiceRepo(db),
            app_service_operation_repo=LightAppServiceOperationRepo(db),
            app_event_repo=AppEventRepo(db),
            app_ingress_repo=LightAppIngressRepo(db),
            app_webhook_repo=LightAppWebhookRepo(db),
            app_schedule_repo=LightAppScheduleRepo(db),
            app_setup_plan_repo=AppSetupPlanRepo(db),
            app_task_repo=AppTaskRepo(db),
            voice_provider_repo=SealedVoiceProviderRepo(VoiceProviderRepo(db), secret_repo),
            care_push_repo=CarePushRepo(db),
            proactive_care_config_repo=ProactiveCareConfigRepo(db),
            autonomy_policy_repo=AutonomyPolicyRepo(db),
            sso_repo=SsoRepo(db),
            team_goal_repo=TeamGoalRepo(db),
            goal_deliverable_repo=GoalDeliverableRepo(db),
            team_task_repo=TeamTaskRepo(db),
            team_runtime_repo=TeamRuntimeRepo(db),
            team_event_repo=TeamEventRepo(db),
            team_decision_repo=TeamDecisionRepo(db),
            team_wait_repo=TeamWaitRepo(db),
            team_task_deps_repo=TeamTaskDepsRepo(db),
            team_task_review_repo=TeamTaskReviewRepo(db),
            hitl_repo=TeamHitlPendingRepo(db),
            external_source_repo=ExternalSourceRepo(db),
            external_subscription_repo=ExternalSubscriptionRepo(db),
            external_event_repo=ExternalEventRepo(db),
            external_delivery_repo=ExternalDeliveryRepo(db),
            user_group_repo=UserGroupRepo(db),
            user_group_member_repo=UserGroupMemberRepo(db),
            resource_group_grant_repo=ResourceGroupGrantRepo(db),
            user_totp_repo=UserTotpRepo(db),
            user_webauthn_repo=UserWebauthnRepo(db),
            user_recovery_code_repo=UserRecoveryCodeRepo(db),
            auth_challenge_repo=AuthChallengeRepo(db),
            profile_avatar_repo=ProfileAvatarRepo(db),
            control_file_repo=ControlFileRepo(db),
            quota_repo=QuotaRepo(db),
            realtime_frame_repo=RealtimeFrameRepo(db),
            token_quota_repo=TokenQuotaRepo(db),
            app_budget_repo=AppBudgetRepo(db),
            upload_session_repo=UploadSessionRepo(db),
        )


@dataclass(frozen=True)
class SharedServices:
    paths: PathLayout
    config: OctopConfig
    repos: RepoBundle

    @property
    def db(self) -> DatabasePool:
        return self.repos.db

    @property
    def user_repo(self) -> UserRepo:
        return self.repos.user_repo

    @property
    def user_policy_repo(self) -> UserPolicyRepo:
        return self.repos.user_policy_repo

    @property
    def invite_repo(self) -> InviteRepo:
        return self.repos.invite_repo

    @property
    def agent_repo(self) -> AgentRepo:
        return self.repos.agent_repo

    @property
    def provider_repo(self) -> SealedProviderRepo:
        return self.repos.provider_repo

    @property
    def channel_repo(self) -> ChannelRepo:
        return self.repos.channel_repo

    @property
    def channel_identity_repo(self) -> ChannelIdentityRepo:
        return self.repos.channel_identity_repo

    @property
    def channel_bind_code_repo(self) -> ChannelBindCodeRepo:
        return self.repos.channel_bind_code_repo

    @property
    def channel_link_code_repo(self) -> ChannelLinkCodeRepo:
        return self.repos.channel_link_code_repo

    @property
    def cron_repo(self) -> CronJobRepo:
        return self.repos.cron_repo

    @property
    def cron_run_repo(self) -> CronRunRepo:
        return self.repos.cron_run_repo

    @property
    def hitl_pending_repo(self) -> HitlPendingRepo:
        return self.repos.hitl_pending_repo

    @property
    def session_repo(self) -> SessionRepo:
        return self.repos.session_repo

    @property
    def thread_repo(self) -> ThreadRepo:
        return self.repos.thread_repo

    @property
    def thread_message_repo(self) -> ThreadMessageRepo:
        return self.repos.thread_message_repo

    @property
    def thread_share_repo(self) -> ThreadShareRepo:
        return self.repos.thread_share_repo

    @property
    def trajectory_event_repo(self) -> TrajectoryEventRepo:
        return self.repos.trajectory_event_repo

    @property
    def secret_repo(self) -> SecretRepo:
        return self.repos.secret_repo

    @property
    def audit_repo(self) -> AuditRepo:
        return self.repos.audit_repo

    @property
    def usage_repo(self) -> UsageRepo:
        return self.repos.usage_repo

    @property
    def settings_repo(self) -> SettingsRepo:
        return self.repos.settings_repo

    @property
    def storage_backend_repo(self) -> SealedBackendRepo:
        return self.repos.storage_backend_repo

    @property
    def bridge_connection_repo(self) -> BridgeConnectionRepo:
        return self.repos.bridge_connection_repo

    @property
    def connector_repo(self) -> ConnectorRepo:
        return self.repos.connector_repo

    @property
    def connector_cli_state_repo(self) -> ConnectorCliStateRepo:
        return self.repos.connector_cli_state_repo

    @property
    def skill_package_repo(self) -> SkillPackageRepo:
        return self.repos.skill_package_repo

    @property
    def published_expert_repo(self) -> PublishedExpertRepo:
        return self.repos.published_expert_repo

    @property
    def market_expert_repo(self) -> MarketExpertRepo:
        return self.repos.market_expert_repo

    @property
    def knowledge_repo(self) -> KnowledgeRepo:
        return self.repos.knowledge_repo

    @property
    def notification_repo(self) -> NotificationRepo:
        return self.repos.notification_repo

    @property
    def light_app_repo(self) -> LightAppRepo:
        return self.repos.light_app_repo

    @property
    def light_app_board_repo(self) -> LightAppBoardRepo:
        return self.repos.light_app_board_repo

    @property
    def app_access_repo(self) -> AppAccessRequestRepo:
        return self.repos.app_access_repo

    @property
    def app_access_code_repo(self) -> AppAccessCodeRepo:
        return self.repos.app_access_code_repo

    @property
    def app_member_invite_repo(self) -> AppMemberInviteRepo:
        return self.repos.app_member_invite_repo

    @property
    def app_join_code_repo(self) -> AppJoinCodeRepo:
        return self.repos.app_join_code_repo

    @property
    def app_session_repo(self) -> AppSessionRepo:
        return self.repos.app_session_repo

    @property
    def app_binding_repo(self) -> LightAppBindingRepo:
        return self.repos.app_binding_repo

    @property
    def app_service_repo(self) -> LightAppServiceRepo:
        return self.repos.app_service_repo

    @property
    def app_service_operation_repo(self) -> LightAppServiceOperationRepo:
        return self.repos.app_service_operation_repo

    @property
    def app_event_repo(self) -> AppEventRepo:
        return self.repos.app_event_repo

    @property
    def app_schedule_repo(self) -> LightAppScheduleRepo:
        return self.repos.app_schedule_repo

    @property
    def app_setup_plan_repo(self) -> AppSetupPlanRepo:
        return self.repos.app_setup_plan_repo

    @property
    def app_task_repo(self) -> AppTaskRepo:
        return self.repos.app_task_repo

    @property
    def voice_provider_repo(self) -> SealedVoiceProviderRepo:
        return self.repos.voice_provider_repo

    @property
    def care_push_repo(self) -> CarePushRepo:
        return self.repos.care_push_repo

    @property
    def proactive_care_config_repo(self) -> ProactiveCareConfigRepo:
        return self.repos.proactive_care_config_repo

    @property
    def autonomy_policy_repo(self) -> AutonomyPolicyRepo:
        return self.repos.autonomy_policy_repo

    @property
    def sso_repo(self) -> SsoRepo:
        return self.repos.sso_repo

    @property
    def team_goal_repo(self) -> TeamGoalRepo:
        return self.repos.team_goal_repo

    @property
    def goal_deliverable_repo(self) -> GoalDeliverableRepo:
        return self.repos.goal_deliverable_repo

    @property
    def team_task_repo(self) -> TeamTaskRepo:
        return self.repos.team_task_repo

    @property
    def team_runtime_repo(self) -> TeamRuntimeRepo:
        return self.repos.team_runtime_repo

    @property
    def team_event_repo(self) -> TeamEventRepo:
        return self.repos.team_event_repo

    @property
    def team_decision_repo(self) -> TeamDecisionRepo:
        return self.repos.team_decision_repo

    @property
    def team_wait_repo(self) -> TeamWaitRepo:
        return self.repos.team_wait_repo

    @property
    def team_task_deps_repo(self) -> TeamTaskDepsRepo:
        return self.repos.team_task_deps_repo

    @property
    def team_task_review_repo(self) -> TeamTaskReviewRepo:
        return self.repos.team_task_review_repo

    @property
    def hitl_repo(self) -> TeamHitlPendingRepo:
        return self.repos.hitl_repo

    @property
    def external_source_repo(self) -> ExternalSourceRepo:
        return self.repos.external_source_repo

    @property
    def external_subscription_repo(self) -> ExternalSubscriptionRepo:
        return self.repos.external_subscription_repo

    @property
    def external_event_repo(self) -> ExternalEventRepo:
        return self.repos.external_event_repo

    @property
    def external_delivery_repo(self) -> ExternalDeliveryRepo:
        return self.repos.external_delivery_repo

    @property
    def user_totp_repo(self) -> UserTotpRepo:
        return self.repos.user_totp_repo

    @property
    def user_webauthn_repo(self) -> UserWebauthnRepo:
        return self.repos.user_webauthn_repo

    @property
    def user_recovery_code_repo(self) -> UserRecoveryCodeRepo:
        return self.repos.user_recovery_code_repo

    @property
    def auth_challenge_repo(self) -> AuthChallengeRepo:
        return self.repos.auth_challenge_repo

    @property
    def profile_avatar_repo(self) -> ProfileAvatarRepo:
        return self.repos.profile_avatar_repo

    @property
    def control_file_repo(self) -> ControlFileRepo:
        return self.repos.control_file_repo

    @property
    def quota_repo(self) -> QuotaRepo:
        return self.repos.quota_repo

    @property
    def realtime_frame_repo(self) -> RealtimeFrameRepo:
        return self.repos.realtime_frame_repo

    @property
    def token_quota_repo(self) -> TokenQuotaRepo:
        return self.repos.token_quota_repo

    @property
    def app_budget_repo(self) -> AppBudgetRepo:
        return self.repos.app_budget_repo

    @property
    def upload_session_repo(self) -> UploadSessionRepo:
        return self.repos.upload_session_repo

    def avatars(self, kind: str) -> Any:
        from octop.infra.users.profile_avatar import AvatarNamespace

        return AvatarNamespace(self.profile_avatar_repo, kind)


def build_shared_services(
    *, db: DatabasePool, paths: PathLayout, config: OctopConfig
) -> SharedServices:
    return SharedServices(
        paths=paths,
        config=config,
        repos=RepoBundle.from_pool(db),
    )
