// AIMS ORBIT - game-owned character registry and cached semantic bone bindings.
using System;
using System.Collections.Generic;
using UnityEngine;

namespace AimsOrbit.Runtime
{
    [DefaultExecutionOrder(900)]
    public sealed class AimsTargetCharacter : MonoBehaviour
    {
        private static readonly List<AimsTargetCharacter> Registry = new List<AimsTargetCharacter>(64);
        public static IReadOnlyList<AimsTargetCharacter> ActiveCharacters { get { return Registry; } }

        [Header("Game-owned target state")]
        public string entityId;
        public string displayName;
        public bool isEnemy = false;
        public bool isAlive = true;
        public bool isEngaged;
        public bool isVisible = true;
        public bool hasHealthData;
        [Min(0f)] public float health = 100f;
        [Min(0.01f)] public float maxHealth = 100f;
        public Animator animator;

        [Header("Rig discovery")]
        public Transform rigRoot;
        public bool discoverBonesByName = true;

        [Header("Optional explicit bindings for generic/custom rigs")]
        public AimsBoneBinding[] customBones = new AimsBoneBinding[0];

        [Header("Optional direct references (override automatic mapping)")]
        public Transform head;
        public Transform neck;
        public Transform upperChest;
        public Transform chest;
        public Transform spine;
        public Transform pelvis;
        public Transform leftShoulder;
        public Transform rightShoulder;
        public Transform leftHand;
        public Transform rightHand;
        public Transform leftKnee;
        public Transform rightKnee;
        public Transform leftFoot;
        public Transform rightFoot;

        private readonly Dictionary<string, Transform> _bones = new Dictionary<string, Transform>(StringComparer.OrdinalIgnoreCase);
        private Vector3 _lastRootPosition;
        private float _lastRootSampleTime;
        private Vector3 _estimatedVelocity;
        private sealed class BoneMotionSample
        {
            public Vector3 position;
            public Vector3 velocity;
            public Vector3 acceleration;
            public float time;
            public bool initialized;
        }
        private readonly Dictionary<string, BoneMotionSample> _boneMotion =
            new Dictionary<string, BoneMotionSample>(StringComparer.OrdinalIgnoreCase);

        private void Awake()
        {
            if (animator == null) animator = GetComponentInChildren<Animator>(true);
            if (rigRoot == null) rigRoot = transform;
            RebuildRigMap();
        }

        private void OnEnable()
        {
            if (!Registry.Contains(this)) Registry.Add(this);
        }

        private void OnDisable()
        {
            Registry.Remove(this);
            _lastRootSampleTime = 0f;
            _estimatedVelocity = Vector3.zero;
            _boneMotion.Clear();
        }

        // Call after a runtime model/skin swap to refresh references. Normal per-frame use
        // does not scan the hierarchy; the cache is built once during Awake.
        public void RebuildRigMap()
        {
            _bones.Clear();
            Put("head", head);
            Put("neck", neck);
            Put("upper_chest", upperChest);
            Put("chest", chest);
            Put("spine", spine);
            Put("pelvis", pelvis);
            Put("left_shoulder", leftShoulder);
            Put("right_shoulder", rightShoulder);
            Put("left_hand", leftHand);
            Put("right_hand", rightHand);
            Put("left_knee", leftKnee);
            Put("right_knee", rightKnee);
            Put("left_foot", leftFoot);
            Put("right_foot", rightFoot);

            if (customBones != null)
            {
                for (int i = 0; i < customBones.Length; i++)
                {
                    AimsBoneBinding binding = customBones[i];
                    if (binding != null && !string.IsNullOrEmpty(binding.semantic_key) && binding.bone != null)
                        Put(binding.semantic_key, binding.bone);
                }
            }

            // Humanoid API is authoritative when available; explicit/custom mappings win.
            if (animator != null && animator.isHuman)
            {
                PutIfMissing("head", SafeHumanoidBone(HumanBodyBones.Head));
                PutIfMissing("neck", SafeHumanoidBone(HumanBodyBones.Neck));
                PutIfMissing("upper_chest", SafeHumanoidBone(HumanBodyBones.UpperChest));
                PutIfMissing("chest", SafeHumanoidBone(HumanBodyBones.Chest));
                PutIfMissing("spine", SafeHumanoidBone(HumanBodyBones.Spine));
                PutIfMissing("pelvis", SafeHumanoidBone(HumanBodyBones.Hips));
                PutIfMissing("left_shoulder", SafeHumanoidBone(HumanBodyBones.LeftShoulder));
                PutIfMissing("right_shoulder", SafeHumanoidBone(HumanBodyBones.RightShoulder));
                PutIfMissing("left_hand", SafeHumanoidBone(HumanBodyBones.LeftHand));
                PutIfMissing("right_hand", SafeHumanoidBone(HumanBodyBones.RightHand));
                PutIfMissing("left_knee", SafeHumanoidBone(HumanBodyBones.LeftLowerLeg));
                PutIfMissing("right_knee", SafeHumanoidBone(HumanBodyBones.RightLowerLeg));
                PutIfMissing("left_foot", SafeHumanoidBone(HumanBodyBones.LeftFoot));
                PutIfMissing("right_foot", SafeHumanoidBone(HumanBodyBones.RightFoot));
            }

            // Humanoid API is preferred; name discovery is only a fallback for Generic rigs
            // and unresolved joints. Explicit and custom assignments remain highest priority.
            if (discoverBonesByName && rigRoot != null)
            {
                Transform[] hierarchy = rigRoot.GetComponentsInChildren<Transform>(true);
                AutoBind("head", hierarchy, "head", "mixamorighead", "bip001head", "j_head");
                AutoBind("neck", hierarchy, "neck", "mixamorigneck", "bip001neck", "j_neck");
                AutoBind("upper_chest", hierarchy, "upperchest", "spine2", "mixamorigspine2", "bip001spine2");
                AutoBind("chest", hierarchy, "chest", "spine1", "mixamorigspine1", "bip001spine1");
                AutoBind("spine", hierarchy, "spine", "mixamorigspine", "bip001spine", "spine0");
                AutoBind("pelvis", hierarchy, "hips", "pelvis", "mixamorighips", "bip001pelvis");
                AutoBind("left_shoulder", hierarchy, "leftshoulder", "shoulder_l", "mixamorigleftshoulder", "bip001lclavicle");
                AutoBind("right_shoulder", hierarchy, "rightshoulder", "shoulder_r", "mixamorigrightshoulder", "bip001rclavicle");
                AutoBind("left_hand", hierarchy, "lefthand", "hand_l", "mixamoriglefthand", "bip001lhand");
                AutoBind("right_hand", hierarchy, "righthand", "hand_r", "mixamorigrighthand", "bip001rhand");
                AutoBind("left_knee", hierarchy, "leftknee", "leftlowerleg", "calf_l", "mixamorigleftleg");
                AutoBind("right_knee", hierarchy, "rightknee", "rightlowerleg", "calf_r", "mixamorigrightleg");
                AutoBind("left_foot", hierarchy, "leftfoot", "foot_l", "mixamorigleftfoot", "bip001lfoot");
                AutoBind("right_foot", hierarchy, "rightfoot", "foot_r", "mixamorigrightfoot", "bip001rfoot");
            }
        }

        // The user/game can update authoritative state from its own entity model.
        public void SetGameState(bool enemy, bool alive, bool engaged)
        {
            isEnemy = enemy;
            isAlive = alive;
            isEngaged = engaged;
        }

        // Feed display metadata from the authoritative game model. Call this when the
        // entity's identity/team/visibility/health changes; the bridge only serializes it.
        public void SetTelemetryState(string id, string name, bool enemy, bool alive,
            bool engaged, bool visible, bool healthAvailable, float currentHealth, float maximumHealth)
        {
            entityId = id ?? string.Empty;
            displayName = name ?? string.Empty;
            isEnemy = enemy;
            isAlive = alive;
            isEngaged = engaged;
            isVisible = visible;
            hasHealthData = healthAvailable;
            maxHealth = Mathf.Max(0.01f, maximumHealth);
            health = Mathf.Clamp(currentHealth, 0f, maxHealth);
        }

        private void AutoBind(string semantic, Transform[] hierarchy, params string[] aliases)
        {
            if (_bones.ContainsKey(semantic)) return;
            Transform match = null;
            int matchCount = 0;
            for (int i = 0; i < hierarchy.Length; i++)
            {
                string candidate = NormalizeName(hierarchy[i].name);
                for (int a = 0; a < aliases.Length; a++)
                {
                    if (candidate != NormalizeName(aliases[a])) continue;
                    match = hierarchy[i];
                    matchCount++;
                    break;
                }
            }
            // Ambiguous names are left unresolved. A custom binding can disambiguate them.
            if (matchCount == 1 && match != null) _bones[semantic] = match;
        }

        private static string NormalizeName(string value)
        {
            if (string.IsNullOrEmpty(value)) return string.Empty;
            char[] chars = new char[value.Length];
            int count = 0;
            for (int i = 0; i < value.Length; i++)
            {
                char c = char.ToLowerInvariant(value[i]);
                if (char.IsLetterOrDigit(c)) chars[count++] = c;
            }
            return new string(chars, 0, count);
        }

        private Transform SafeHumanoidBone(HumanBodyBones bone)
        {
            try { return animator.GetBoneTransform(bone); }
            catch (Exception) { return null; }
        }

        private void Put(string key, Transform value)
        {
            if (!string.IsNullOrEmpty(key) && value != null) _bones[key] = value;
        }

        private void PutIfMissing(string key, Transform value)
        {
            if (!_bones.ContainsKey(key) && value != null) _bones[key] = value;
        }

        public Transform GetBone(string semanticKey)
        {
            Transform value;
            return _bones.TryGetValue(semanticKey, out value) ? value : null;
        }

        // Root velocity is used only when optional prediction is enabled.

        // Samples the selected live Transform after animation and predicts its future
        // world position using filtered per-bone velocity plus bounded acceleration.
        // Smoothing is a coefficient in [0, 0.98]; higher values damp noisy velocity.
        public Vector3 PredictBoneWorldPosition(string semanticKey, float horizonMs,
            float accelerationWeight, float velocitySmoothing, float maxLeadMeters)
        {
            Transform bone = GetBone(semanticKey);
            if (bone == null) return transform.position;
            Vector3 current = bone.position;
            float now = Time.unscaledTime;
            BoneMotionSample sample;
            if (!_boneMotion.TryGetValue(semanticKey, out sample))
            {
                sample = new BoneMotionSample();
                _boneMotion[semanticKey] = sample;
            }

            if (sample.initialized)
            {
                float dt = now - sample.time;
                if (dt >= 0.004f && dt <= 0.20f)
                {
                    Vector3 rawVelocity = (current - sample.position) / dt;
                    if (rawVelocity.magnitude > 55f) rawVelocity = Vector3.zero;
                    Vector3 previousVelocity = sample.velocity;
                    float blend = 1f - Mathf.Clamp(velocitySmoothing, 0f, 0.98f);
                    sample.velocity = Vector3.Lerp(previousVelocity, rawVelocity, blend);
                    Vector3 rawAcceleration = (sample.velocity - previousVelocity) / dt;
                    if (rawAcceleration.magnitude > 180f) rawAcceleration = rawAcceleration.normalized * 180f;
                    sample.acceleration = Vector3.Lerp(sample.acceleration, rawAcceleration, 0.35f);
                }
                else
                {
                    sample.velocity = Vector3.zero;
                    sample.acceleration = Vector3.zero;
                }
            }

            sample.position = current;
            sample.time = now;
            sample.initialized = true;

            float horizon = Mathf.Clamp(horizonMs, 0f, 250f) / 1000f;
            Vector3 lead = sample.velocity * horizon +
                0.5f * sample.acceleration * horizon * horizon * Mathf.Clamp(accelerationWeight, 0f, 1.5f);
            float maxLead = Mathf.Clamp(maxLeadMeters, 0f, 8f);
            if (maxLead <= 0f) lead = Vector3.zero;
            else if (lead.magnitude > maxLead) lead = lead.normalized * maxLead;
            return current + lead;
        }

        public Vector3 SampleVelocity(float now)
        {
            Vector3 current = transform.position;
            if (_lastRootSampleTime > 0f)
            {
                float elapsed = now - _lastRootSampleTime;
                if (elapsed >= 0.005f && elapsed <= 0.20f)
                {
                    Vector3 velocity = (current - _lastRootPosition) / elapsed;
                    _estimatedVelocity = velocity.magnitude <= 35f ? velocity : Vector3.zero;
                }
                else _estimatedVelocity = Vector3.zero;
            }
            _lastRootPosition = current;
            _lastRootSampleTime = now;
            return _estimatedVelocity;
        }
    }
}
