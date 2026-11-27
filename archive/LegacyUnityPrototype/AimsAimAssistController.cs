// AIMS ORBIT - frame-driven FOV selection and aim-correction output.
using System;
using System.Collections.Generic;
using System.IO;
using UnityEngine;

namespace AimsOrbit.Runtime
{
    [DefaultExecutionOrder(1000)]
    public sealed class AimsAimAssistController : MonoBehaviour
    {
        [Header("Camera and game aim integration")]
        public Camera aimCamera;
        public MonoBehaviour aimSinkBehaviour;
        public Transform directAimPivot;
        public bool applyDirectlyToPivot = false;

        [Header("Visibility query")]
        [Tooltip("Set this to world-occluder layers. Exclude character layers when possible.")]
        public LayerMask occlusionMask = ~0;
        [Tooltip("Optional local-player root whose colliders should not block the visibility ray.")]
        public Transform localPlayerRootToIgnore;

        [Header("Profile")]
        public string profileRelativePath = "AimsOrbit/aim_profile.json";
        public bool loadProfileOnStart = true;

        public string SelectedEntityId { get; private set; }
        public string SelectedBone { get; private set; }
        public Vector2 LastAimDeltaDegrees { get; private set; }
        public float LastAngularError { get; private set; }
        public float LastDistance { get; private set; }

        private AimsAimProfile _profile = new AimsAimProfile();
        private AimsTargetCharacter _lockedTarget;
        private KeyCode _activationKey = KeyCode.Mouse1;
        private bool _toggleActive;
        private bool _externalActivationDown;
        private bool _externalActivationWasDown;
        private IAimsAimSink _aimSink;

        [Header("Optional new Input System integration")]
        public bool useExternalActivationInput = false;
        private readonly List<Candidate> _candidateBuffer = new List<Candidate>(64);
        private readonly RaycastHit[] _rayHitBuffer = new RaycastHit[32];

        private struct Candidate
        {
            public AimsTargetCharacter actor;
            public Transform bone;
            public Vector3 point;
            public float distance;
            public float angle;
            public bool engaged;
        }

        private void Start()
        {
            if (aimCamera == null) aimCamera = Camera.main;
            if (aimSinkBehaviour != null)
            {
                _aimSink = aimSinkBehaviour as IAimsAimSink;
                if (_aimSink == null)
                    Debug.LogError("AIMS ORBIT: aimSinkBehaviour does not implement IAimsAimSink.");
            }
            if (loadProfileOnStart) LoadProfile();
        }

        private void OnDisable()
        {
            _lockedTarget = null;
            if (_aimSink != null) _aimSink.ApplyAimDelta(Vector2.zero);
        }

        public void LoadProfile()
        {
            string fullPath = Path.Combine(Application.persistentDataPath, profileRelativePath);
            if (!File.Exists(fullPath))
            {
                Debug.LogWarning("AIMS ORBIT profile not found; aim-assist remains disabled: " + fullPath);
                _profile.enabled = false;
                return;
            }
            try
            {
                AimsAimProfile loaded = JsonUtility.FromJson<AimsAimProfile>(File.ReadAllText(fullPath));
                if (loaded == null || loaded.schema_version != 1)
                    throw new InvalidDataException("Unsupported AIMS profile schema");
                SanitizeProfile(loaded);
                if (loaded.enabled && _aimSink == null && !(applyDirectlyToPivot && directAimPivot != null))
                    throw new InvalidOperationException("Aim profile is enabled but no IAimsAimSink is assigned.");
                _profile = loaded;
                RefreshActivationKey();
                Debug.Log("AIMS ORBIT profile loaded. Method=" + _profile.aim_method + ", bone=" + _profile.target_bone + ", enabled=" + _profile.enabled);
            }
            catch (Exception ex)
            {
                _profile.enabled = false;
                Debug.LogError("AIMS ORBIT profile rejected; aim-assist disabled. " + ex.Message);
            }
        }

        public bool ApplyRuntimeProfile(AimsAimProfile profile)
        {
            try
            {
                if (profile == null || profile.schema_version != 1)
                    throw new InvalidDataException("Unsupported AIMS profile schema");
                SanitizeProfile(profile);
                if (profile.enabled && _aimSink == null && !(applyDirectlyToPivot && directAimPivot != null))
                    throw new InvalidOperationException("Aim is enabled but no IAimsAimSink is assigned.");
                _profile = profile;
                RefreshActivationKey();
                return true;
            }
            catch (Exception ex)
            {
                Debug.LogError("AIMS ORBIT runtime profile rejected: " + ex.Message);
                return false;
            }
        }

        public bool ApplyRuntimeProfileJson(string json)
        {
            try
            {
                AimsAimProfile loaded = JsonUtility.FromJson<AimsAimProfile>(json);
                if (loaded == null || loaded.schema_version != 1)
                    throw new InvalidDataException("Unsupported AIMS profile schema");
                SanitizeProfile(loaded);
                if (loaded.enabled && _aimSink == null && !(applyDirectlyToPivot && directAimPivot != null))
                    throw new InvalidOperationException("Aim is enabled but no IAimsAimSink is assigned.");
                _profile = loaded;
                RefreshActivationKey();
                return true;
            }
            catch (Exception ex)
            {
                Debug.LogError("AIMS ORBIT runtime profile rejected: " + ex.Message);
                return false;
            }
        }

        private void RefreshActivationKey()
        {
            _toggleActive = false;
            if (string.IsNullOrEmpty(_profile.activation_key) ||
                !Enum.TryParse<KeyCode>(_profile.activation_key, true, out _activationKey))
            {
                _activationKey = KeyCode.Mouse1;
                Debug.LogWarning("AIMS ORBIT: invalid activation key; using Mouse1.");
            }
        }

        private void Update()
        {
            if (!_profile.enabled || _profile.activation_mode != "toggle" || useExternalActivationInput) return;
            if (Input.GetKeyDown(_activationKey)) _toggleActive = !_toggleActive;
        }

        // New Input System or custom game input can feed this method from its own action map.
        // For toggle mode, a rising edge flips the state; for hold mode, the current value is used.
        public void SetExternalActivationState(bool pressed)
        {
            if (pressed && !_externalActivationWasDown && _profile.activation_mode == "toggle")
                _toggleActive = !_toggleActive;
            _externalActivationWasDown = pressed;
            _externalActivationDown = pressed;
        }

        private bool IsActivationActive()
        {
            if (string.Equals(_profile.activation_key, "None", StringComparison.OrdinalIgnoreCase)) return true;
            if (_profile.activation_mode == "toggle") return _toggleActive;
            return useExternalActivationInput ? _externalActivationDown : Input.GetKey(_activationKey);
        }

        private static void SanitizeProfile(AimsAimProfile p)
        {
            string[] bones = { "head", "neck", "upper_chest", "chest", "spine", "pelvis", "left_shoulder", "right_shoulder", "left_hand", "right_hand", "left_knee", "right_knee", "left_foot", "right_foot" };
            bool found = false;
            for (int i = 0; i < bones.Length; i++) if (bones[i] == p.target_bone) found = true;
            if (!found) throw new InvalidDataException("Unknown target_bone: " + p.target_bone);
            if (p.acquisition_mode != "engaged_or_near" && p.acquisition_mode != "engaged_first" && p.acquisition_mode != "near_only" && p.acquisition_mode != "any")
                throw new InvalidDataException("Unknown acquisition_mode: " + p.acquisition_mode);
            if (p.aim_method != "classic" && p.aim_method != "aim_ai")
                throw new InvalidDataException("Unknown aim_method: " + p.aim_method);
            if (p.activation_mode != "hold" && p.activation_mode != "toggle")
                throw new InvalidDataException("Unknown activation_mode: " + p.activation_mode);
            p.fov_radius_deg = Mathf.Clamp(p.fov_radius_deg, 0.1f, 45f);
            p.activation_distance_m = Mathf.Clamp(p.activation_distance_m, 0f, 2000f);
            p.max_distance_m = Mathf.Clamp(p.max_distance_m, 0.1f, 5000f);
            p.smoothing_ms = Mathf.Clamp(p.smoothing_ms, 1f, 2000f);
            p.max_turn_rate_deg_s = Mathf.Clamp(p.max_turn_rate_deg_s, 1f, 2000f);
            p.prediction_ms = Mathf.Clamp(p.prediction_ms, 0f, 200f);
            p.ai_prediction_horizon_ms = Mathf.Clamp(p.ai_prediction_horizon_ms, 0f, 250f);
            p.ai_acceleration_weight = Mathf.Clamp(p.ai_acceleration_weight, 0f, 1.5f);
            p.ai_velocity_smoothing = Mathf.Clamp(p.ai_velocity_smoothing, 0f, 0.98f);
            p.ai_max_lead_m = Mathf.Clamp(p.ai_max_lead_m, 0f, 8f);
            p.lock_hysteresis_deg = Mathf.Clamp(p.lock_hysteresis_deg, 0f, 10f);
        }

        private void LateUpdate()
        {
            if (!_profile.enabled || aimCamera == null || !IsActivationActive())
            {
                ClearSelection();
                return;
            }

            float dt = Time.deltaTime;
            if (dt <= 0f || dt > 0.25f) { ClearSelection(); return; }
            Candidate best = default(Candidate);
            Candidate locked = default(Candidate);
            bool hasBest = false;
            bool hasLocked = false;
            List<Candidate> candidates = _candidateBuffer;
            candidates.Clear();
            Vector3 cameraPosition = aimCamera.transform.position;
            Vector3 cameraForward = aimCamera.transform.forward;
            float maxDistanceSquared = _profile.max_distance_m * _profile.max_distance_m;
            float activationDistanceSquared = _profile.activation_distance_m * _profile.activation_distance_m;

            // The registry is event-maintained by OnEnable/OnDisable. Each frame we first
            // filter by alive/team/engagement/range, then sample ONLY the selected bone.
            IReadOnlyList<AimsTargetCharacter> actors = AimsTargetCharacter.ActiveCharacters;
            for (int i = 0; i < actors.Count; i++)
            {
                AimsTargetCharacter actor = actors[i];
                if (actor == null || !actor.isEnemy || !actor.isAlive) continue;
                Vector3 rootOffset = actor.transform.position - cameraPosition;
                float distanceSquared = rootOffset.sqrMagnitude;
                if (distanceSquared > maxDistanceSquared) continue;
                float distance = Mathf.Sqrt(distanceSquared);
                bool inProximity = distanceSquared <= activationDistanceSquared;
                bool activationAllowed = _profile.acquisition_mode == "any" ||
                    _profile.acquisition_mode == "near_only" && inProximity ||
                    (_profile.acquisition_mode == "engaged_or_near" || _profile.acquisition_mode == "engaged_first") && (actor.isEngaged || inProximity);
                if (!activationAllowed) continue;

                Transform bone = actor.GetBone(_profile.target_bone);
                if (bone == null) continue; // Never silently substitute chest/center for a missing head.
                Vector3 point;
                if (_profile.aim_method == "aim_ai")
                {
                    point = actor.PredictBoneWorldPosition(_profile.target_bone,
                        _profile.ai_prediction_horizon_ms, _profile.ai_acceleration_weight,
                        _profile.ai_velocity_smoothing, _profile.ai_max_lead_m);
                }
                else
                {
                    point = bone.position;
                    if (_profile.prediction_ms > 0f)
                        point += actor.SampleVelocity(Time.unscaledTime) * (_profile.prediction_ms / 1000f);
                }
                Vector3 direction = point - cameraPosition;
                float pointDistance = direction.magnitude;
                if (pointDistance < 0.0001f) continue;
                float angle = Vector3.Angle(cameraForward, direction);
                if (angle > _profile.fov_radius_deg) continue;
                if (_profile.require_line_of_sight && !HasLineOfSight(actor, cameraPosition, direction, pointDistance)) continue;

                Candidate c = new Candidate();
                c.actor = actor;
                c.bone = bone;
                c.point = point;
                c.distance = distance;
                c.angle = angle;
                c.engaged = actor.isEngaged;
                candidates.Add(c);
                if (actor == _lockedTarget) { locked = c; hasLocked = true; }
                if (!hasBest || Better(c, best)) { best = c; hasBest = true; }
            }

            if (_profile.acquisition_mode == "engaged_first")
            {
                Candidate engagedBest = default(Candidate);
                bool hasEngagedBest = false;
                for (int i = 0; i < candidates.Count; i++)
                {
                    Candidate c = candidates[i];
                    if (c.engaged && (!hasEngagedBest || Better(c, engagedBest)))
                    { engagedBest = c; hasEngagedBest = true; }
                }
                if (hasEngagedBest) best = engagedBest;
                if (hasLocked && !locked.engaged) hasLocked = false;
            }

            if (!hasBest || best.actor == null)
            {
                ClearSelection();
                return;
            }
            if (_profile.sticky_target && hasLocked && locked.actor != null &&
                locked.angle <= best.angle + _profile.lock_hysteresis_deg)
                best = locked;

            _lockedTarget = best.actor;
            SelectedEntityId = string.IsNullOrEmpty(best.actor.entityId)
                ? best.actor.GetInstanceID().ToString() : best.actor.entityId;
            SelectedBone = _profile.target_bone;
            LastAngularError = best.angle;
            LastDistance = best.distance;

            Vector3 worldPoint = best.point;
            Vector3 localDirection = aimCamera.transform.InverseTransformDirection((worldPoint - cameraPosition).normalized);
            float yaw = Mathf.Atan2(localDirection.x, localDirection.z) * Mathf.Rad2Deg;
            float pitch = Mathf.Atan2(localDirection.y, Mathf.Sqrt(localDirection.x * localDirection.x + localDirection.z * localDirection.z)) * Mathf.Rad2Deg;
            float alpha = 1f - Mathf.Exp(-dt / Mathf.Max(0.001f, _profile.smoothing_ms / 1000f));
            float maxStep = _profile.max_turn_rate_deg_s * dt;
            Vector2 correction = new Vector2(yaw * alpha, pitch * alpha);
            // Cap the combined angular step so diagonal corrections cannot exceed the
            // configured turn-rate budget.
            if (correction.magnitude > maxStep)
                correction = correction.normalized * maxStep;
            LastAimDeltaDegrees = correction;

            if (_aimSink != null)
                _aimSink.ApplyAimDelta(LastAimDeltaDegrees);
            else if (applyDirectlyToPivot && directAimPivot != null)
            {
                Quaternion desired = Quaternion.LookRotation(worldPoint - directAimPivot.position, Vector3.up);
                directAimPivot.rotation = Quaternion.RotateTowards(directAimPivot.rotation, desired, _profile.max_turn_rate_deg_s * dt);
            }
        }

        private bool HasLineOfSight(AimsTargetCharacter actor, Vector3 origin, Vector3 direction, float distance)
        {
            Vector3 normalized = direction.normalized;
            float rayDistance = Mathf.Max(0f, distance - 0.025f);
            if (rayDistance <= 0f) return true;
            Vector3 rayOrigin = origin + normalized * 0.02f;
            int hitCount = Physics.RaycastNonAlloc(rayOrigin, normalized, _rayHitBuffer, rayDistance,
                occlusionMask, QueryTriggerInteraction.Ignore);

            // Ignore the target's own colliders and the local camera/player hierarchy.
            // A full buffer is treated as blocked because the result may be truncated.
            if (hitCount >= _rayHitBuffer.Length) return false;
            Transform cameraTransform = aimCamera != null ? aimCamera.transform : null;
            for (int i = 0; i < hitCount; i++)
            {
                Transform hitTransform = _rayHitBuffer[i].transform;
                if (hitTransform == null) continue;
                if (hitTransform == actor.transform || hitTransform.IsChildOf(actor.transform)) continue;
                if (localPlayerRootToIgnore != null &&
                    (hitTransform == localPlayerRootToIgnore || hitTransform.IsChildOf(localPlayerRootToIgnore))) continue;
                // Also ignore colliders on the camera object or an ancestor of the camera.
                if (cameraTransform != null && (hitTransform == cameraTransform || cameraTransform.IsChildOf(hitTransform))) continue;
                return false;
            }
            return true;
        }

        private static bool Better(Candidate a, Candidate b)
        {
            if (a.angle < b.angle - 0.0001f) return true;
            if (Mathf.Abs(a.angle - b.angle) <= 0.0001f && a.distance < b.distance) return true;
            return false;
        }

        private void ClearSelection()
        {
            _lockedTarget = null;
            SelectedEntityId = null;
            SelectedBone = null;
            LastAngularError = 0f;
            LastDistance = 0f;
            LastAimDeltaDegrees = Vector2.zero;
            if (_aimSink != null) _aimSink.ApplyAimDelta(Vector2.zero);
        }

        private void OnDrawGizmosSelected()
        {
            if (_lockedTarget == null || aimCamera == null || _lockedTarget.GetBone(_profile.target_bone) == null) return;
            Transform bone = _lockedTarget.GetBone(_profile.target_bone);
            if (bone == null) return;
            Gizmos.color = Color.cyan;
            Gizmos.DrawWireSphere(bone.position, 0.08f);
            Gizmos.DrawLine(aimCamera.transform.position, bone.position);
        }
    }
}
