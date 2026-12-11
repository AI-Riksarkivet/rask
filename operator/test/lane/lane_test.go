//go:build lane

// Package lane drives the operator against real collaborators, as `dagger call operator-lane` stands them up: a real
// Kubernetes API server, and a real catalog that verifies the operator's ServiceAccount token against it. A resource
// goes in through the Kubernetes API and its outcome is read where a user reads it: the catalog's doors, the resource's
// status, and the audit trail as the catalog exports it.
package lane

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	authenticationv1 "k8s.io/api/authentication/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/kubernetes"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/rest"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
	"sigs.k8s.io/yaml"

	raskv1alpha1 "github.com/AI-Riksarkivet/rask/operator/api/v1alpha1"
	"github.com/AI-Riksarkivet/rask/operator/internal/app"
	"github.com/AI-Riksarkivet/rask/operator/internal/controller"
)

// elsewhere is a namespace the operator does not watch.
const elsewhere = "elsewhere"

// neighbour is a second namespace the operator watches, where another team declares its own tenants: only the ids
// its list names.
const neighbour = "neighbour"

// neighbours is what neighbour may declare: a prefix, and exact ids the tests that race a team for an id name.
var neighbours = controller.Declarable{
	Projects:   []string{"lane-wh-*", "lane-retained"},
	Warehouses: []string{"lane-wh-retained"},
}

// operatorAccount is the operator's ServiceAccount, and the name of the Role and binding its chart renders for it.
const operatorAccount = "rask-operator"

// settle bounds how long a declared outcome may take: the catalog's estate converge grants the operator its role a few
// seconds after the catalog boots, and the operator reads each resource again on a short recheck here.
const settle = 3 * time.Minute

// recheck is how long after a reconcile the operator reads a resource against the catalog again, short here so a test
// sees several rechecks.
const recheck = 3 * time.Second

var (
	admin        client.Client
	catalogURL   string
	catalogToken string
	auditorToken string
	namespace    string
	principal    string
	auditFile    string
	// memberToken is a second person's, who administers what a test grants them.
	memberToken string
	// kubeURL, pki, kubeToken and catalogTokenFile are what a second operator process is started with.
	kubeURL          string
	pki              string
	kubeToken        string
	catalogTokenFile string
)

func TestMain(m *testing.M) {
	os.Exit(run(m))
}

func run(m *testing.M) int {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	operatorDone, err := start(ctx)
	if err != nil {
		fmt.Fprintln(os.Stderr, "lane setup:", err)
		return 1
	}

	code := m.Run()

	cancel()

	if err := <-operatorDone; err != nil {
		fmt.Fprintln(os.Stderr, "the operator stopped with:", err)
		return 1
	}

	return code
}

// start lays out the cluster, takes each identity's token, and starts the operator's manager as its own account,
// presenting a token minted for the catalog's audience.
func start(ctx context.Context) (<-chan error, error) {
	pki = os.Getenv("LANE_PKI")
	kubeURL = os.Getenv("LANE_KUBE_URL")
	catalogURL = os.Getenv("LANE_CATALOG_URL")
	namespace = os.Getenv("LANE_OPERATOR_NAMESPACE")
	principal = os.Getenv("LANE_OPERATOR_PRINCIPAL")
	auditFile = os.Getenv("LANE_AUDIT_FILE")

	core, err := layOut(ctx)
	if err != nil {
		return nil, err
	}

	if kubeToken, catalogTokenFile, err = takeTokens(ctx, core); err != nil {
		return nil, err
	}

	if err := waitForCatalog(ctx); err != nil {
		return nil, err
	}

	operatorConfig := &rest.Config{
		Host: kubeURL, BearerToken: kubeToken,
		TLSClientConfig: rest.TLSClientConfig{CAFile: filepath.Join(pki, "ca.crt")},
	}

	done := make(chan error, 1)
	go func() {
		done <- app.Run(ctx, operatorConfig, app.Config{
			CatalogURL:       catalogURL,
			CatalogTokenFile: catalogTokenFile,
			Namespace:        namespace,
			Watch:            controller.Scope{neighbour: neighbours},
			Recheck:          recheck,
			LeaderElection:   true,
			HealthAddr:       "0",
		}, slog.New(slog.NewTextHandler(os.Stderr, nil)))
	}()

	return done, nil
}

// layOut installs the resource definitions and makes the two namespaces and the operator's ServiceAccount with the Role
// its chart renders, as the cluster's administrator; it returns that administrator's typed client.
func layOut(ctx context.Context) (*kubernetes.Clientset, error) {
	adminConfig := &rest.Config{Host: kubeURL, TLSClientConfig: rest.TLSClientConfig{
		CAFile:   filepath.Join(pki, "ca.crt"),
		CertFile: filepath.Join(pki, "admin.crt"),
		KeyFile:  filepath.Join(pki, "admin.key"),
	}}
	if _, err := envtest.InstallCRDs(adminConfig, envtest.CRDInstallOptions{
		Paths:              []string{"../../charts/rask-operator-crds/templates"},
		ErrorIfPathMissing: true,
	}); err != nil {
		return nil, fmt.Errorf("installing the resource definitions: %w", err)
	}

	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		return nil, err
	}

	if err := raskv1alpha1.AddToScheme(scheme); err != nil {
		return nil, err
	}

	var err error
	if admin, err = client.New(adminConfig, client.Options{Scheme: scheme}); err != nil {
		return nil, err
	}

	core, err := kubernetes.NewForConfig(adminConfig)
	if err != nil {
		return nil, err
	}

	for _, name := range []string{namespace, neighbour, elsewhere} {
		if err := admin.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name}}); err != nil {
			return nil, fmt.Errorf("creating namespace %s: %w", name, err)
		}
	}

	if err := admin.Create(ctx, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: operatorAccount, Namespace: namespace}}); err != nil {
		return nil, err
	}

	return core, grantChartRole(ctx)
}

// takeTokens mints the operator's token for the API server and, into a mode-600 file as the kubelet projects it, its
// token for the catalog's audience, and signs the auditor and a member in; it returns the first token and the file's path.
func takeTokens(ctx context.Context, core *kubernetes.Clientset) (string, string, error) {
	apiToken, err := mint(ctx, core, operatorAccount, nil)
	if err != nil {
		return "", "", err
	}

	if catalogToken, err = mint(ctx, core, operatorAccount, []string{"rask-catalog"}); err != nil {
		return "", "", err
	}

	if auditorToken, err = signIn(ctx, "alice@example.com"); err != nil {
		return "", "", err
	}

	if memberToken, err = signIn(ctx, "bob@example.com"); err != nil {
		return "", "", err
	}

	tokenFile := filepath.Join(os.TempDir(), "catalog-token")
	if err := os.WriteFile(tokenFile, []byte(catalogToken), 0o600); err != nil {
		return "", "", err
	}

	return apiToken, tokenFile, nil
}

// grantChartRole binds the operator's account, in each namespace it watches, to every rule controller-gen writes
// (charts/rask-operator/files/role.yaml), as its chart renders a Role in every watched namespace; in its own namespace
// that Role and the election's together hold these rules.
func grantChartRole(ctx context.Context) error {
	raw, err := os.ReadFile("../../charts/rask-operator/files/role.yaml")
	if err != nil {
		return err
	}

	var generated rbacv1.ClusterRole
	if err := yaml.Unmarshal(raw, &generated); err != nil {
		return err
	}

	for _, watched := range []string{namespace, neighbour} {
		role := &rbacv1.Role{ObjectMeta: metav1.ObjectMeta{Name: operatorAccount, Namespace: watched}, Rules: generated.Rules}
		if err := admin.Create(ctx, role); err != nil {
			return err
		}

		if err := admin.Create(ctx, &rbacv1.RoleBinding{
			ObjectMeta: metav1.ObjectMeta{Name: operatorAccount, Namespace: watched},
			RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: operatorAccount},
			Subjects:   []rbacv1.Subject{{Kind: rbacv1.ServiceAccountKind, Name: operatorAccount, Namespace: namespace}},
		}); err != nil {
			return err
		}
	}

	return nil
}

// mint is a token of account for audiences (nil is the API server's own), as the kubelet projects one.
func mint(ctx context.Context, core *kubernetes.Clientset, account string, audiences []string) (string, error) {
	answer, err := core.CoreV1().ServiceAccounts(namespace).CreateToken(ctx, account, &authenticationv1.TokenRequest{
		Spec: authenticationv1.TokenRequestSpec{Audiences: audiences, ExpirationSeconds: ptr.To[int64](3600)},
	}, metav1.CreateOptions{})
	if err != nil {
		return "", fmt.Errorf("minting a token for %s: %w", account, err)
	}

	return answer.Status.Token, nil
}

// signIn is the id_token the stack's Dex issues a person for the catalog's audience, through the password grant of its
// sign-in client, as the governance suite signs in.
func signIn(ctx context.Context, email string) (string, error) {
	form := url.Values{
		"grant_type":    {"password"},
		"client_id":     {"rask-web"},
		"client_secret": {os.Getenv("LANE_DEX_CLIENT_SECRET")},
		"username":      {email},
		"password":      {"password"},
		"scope":         {"openid email federated:id audience:server:client_id:rask-lakehouse"},
	}

	// security: the address is the lane's own Dex, bound by the Dagger function that runs this test, never a caller's.
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, os.Getenv("LANE_DEX_URL")+"/token", strings.NewReader(form.Encode())) //nolint:gosec // G704: the lane's own Dex
	if err != nil {
		return "", err
	}

	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	answer, err := http.DefaultClient.Do(req) //nolint:gosec // G704: the lane's own Dex, as above
	if err != nil {
		return "", fmt.Errorf("signing %s in at Dex: %w", email, err)
	}
	defer closeBody(answer.Body)

	var body struct {
		IDToken string `json:"id_token"`
	}
	if err := json.NewDecoder(answer.Body).Decode(&body); err != nil || body.IDToken == "" {
		return "", fmt.Errorf("dex answered %d with no id_token for %s", answer.StatusCode, email)
	}

	return body.IDToken, nil
}

func waitForCatalog(ctx context.Context) error {
	deadline := time.Now().Add(settle)
	for time.Now().Before(deadline) {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, catalogURL+"/livez", nil)
		if err != nil {
			return err
		}

		if answer, err := http.DefaultClient.Do(req); err == nil {
			_ = answer.Body.Close()

			if answer.StatusCode == http.StatusOK {
				return nil
			}
		}

		time.Sleep(2 * time.Second)
	}

	return fmt.Errorf("the catalog never became live at %s", catalogURL)
}

// declare applies a LakehouseProject and returns its key.
func declare(t *testing.T, ns, name, id string) client.ObjectKey {
	t.Helper()

	project := &raskv1alpha1.LakehouseProject{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns},
		Spec:       raskv1alpha1.LakehouseProjectSpec{ID: id},
	}
	if err := admin.Create(t.Context(), project); err != nil {
		t.Fatalf("applying %s/%s: %v", ns, name, err)
	}

	return client.ObjectKeyFromObject(project)
}

// readyOf waits until the resource's Ready condition describes its current generation and has the wanted status.
func readyOf(t *testing.T, key client.ObjectKey, want metav1.ConditionStatus) (*raskv1alpha1.LakehouseProject, metav1.Condition) {
	t.Helper()

	deadline := time.Now().Add(settle)

	var last raskv1alpha1.LakehouseProject
	for time.Now().Before(deadline) {
		if err := admin.Get(t.Context(), key, &last); err != nil {
			t.Fatalf("reading %s: %v", key, err)
		}

		ready := meta.FindStatusCondition(last.Status.Conditions, controller.ConditionReady)
		if ready != nil && ready.Status == want && ready.ObservedGeneration == last.Generation &&
			last.Status.ObservedGeneration == last.Generation {
			return &last, *ready
		}

		time.Sleep(time.Second)
	}

	t.Fatalf("%s never reported Ready=%s for its generation; status: %+v", key, want, last.Status)

	return nil, metav1.Condition{}
}

// catalogGet calls a catalog read door as the lane's estate admin and decodes the answer.
func catalogGet(t *testing.T, path string, into any) int {
	t.Helper()

	req, err := http.NewRequestWithContext(t.Context(), http.MethodGet, catalogURL+path, nil)
	if err != nil {
		t.Fatal(err)
	}

	req.Header.Set("Authorization", "Bearer "+auditorToken)

	answer, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", path, err)
	}
	defer closeBody(answer.Body)

	if into != nil && answer.StatusCode == http.StatusOK {
		if err := json.NewDecoder(answer.Body).Decode(into); err != nil {
			t.Fatalf("decoding GET %s: %v", path, err)
		}
	}

	return answer.StatusCode
}

// listedProjects is every project id the catalog lists to the estate admin.
func listedProjects(t *testing.T) []string {
	t.Helper()

	var listing struct {
		Projects []struct {
			Project string `json:"project"`
		} `json:"projects"`
	}
	if status := catalogGet(t, "/management/v1/projects", &listing); status != http.StatusOK {
		t.Fatalf("listing projects answered %d", status)
	}

	ids := make([]string, 0, len(listing.Projects))
	for _, p := range listing.Projects {
		ids = append(ids, p.Project)
	}

	return ids
}

func TestADeclaredProjectIsReadableAndReady(t *testing.T) {
	t.Parallel()
	key := declare(t, namespace, "declared", "lane-declared")

	project, ready := readyOf(t, key, metav1.ConditionTrue)
	if ready.Reason != controller.ReasonDeclared {
		t.Errorf("Ready reason = %q, want %q", ready.Reason, controller.ReasonDeclared)
	}

	if project.Status.ObservedGeneration != project.Generation {
		t.Errorf("observedGeneration = %d, want %d", project.Status.ObservedGeneration, project.Generation)
	}

	var record struct {
		Project   string `json:"project"`
		ManagedBy string `json:"managed_by"`
	}
	if status := catalogGet(t, "/management/v1/projects/lane-declared", &record); status != http.StatusOK {
		t.Fatalf("the catalog's read door answered %d for the declared project", status)
	}

	if record.Project != "lane-declared" || record.ManagedBy != byGit {
		t.Errorf("the catalog holds %+v, want project lane-declared managed by git", record)
	}
}

func TestARefusedProjectShowsTheCatalogsProblemAndCreatesNothing(t *testing.T) {
	t.Parallel()

	const refused = "Lane_Refused!"

	key := declare(t, namespace, "refused", refused)

	_, ready := readyOf(t, key, metav1.ConditionFalse)
	if ready.Reason != controller.ReasonRefused {
		t.Fatalf("Ready reason = %q, want %q (message %q)", ready.Reason, controller.ReasonRefused, ready.Message)
	}

	problemType, detail, found := strings.Cut(ready.Message, ": ")
	if !found || problemType == "" || !strings.Contains(detail, refused) {
		t.Errorf("Ready message %q is not the catalog's problem type and its detail naming %q", ready.Message, refused)
	}

	for _, id := range listedProjects(t) {
		if id == refused {
			t.Errorf("the catalog lists the refused project %q", refused)
		}
	}

	// An id no project can have holds nothing, so the resource goes once deleted.
	remove[raskv1alpha1.LakehouseProject](t, key)
	gone[raskv1alpha1.LakehouseProject](t, key)
}

func TestTheOperatorsChangeIsAuditedUnderItsOwnIdentity(t *testing.T) {
	t.Parallel()
	key := declare(t, namespace, "audited", "lane-audited")
	readyOf(t, key, metav1.ConditionTrue)

	deadline := time.Now().Add(settle)
	for time.Now().Before(deadline) {
		if audits(t, map[string]string{"audit.action": "project_create", "audit.subject": principal, "audit.resource": "project:lane-audited"}) > 0 {
			return
		}

		time.Sleep(2 * time.Second)
	}

	t.Fatalf("no audit record of project_create on project:lane-audited by %s reached the collector", principal)
}

func TestTheOperatorReconcilesOnlyTheNamespacesItWatchesAndOnlyTheIdsEachMayDeclare(t *testing.T) {
	t.Parallel()
	unwatched := declare(t, elsewhere, "unwatched", "lane-unwatched")
	watched := declare(t, namespace, "watched", "lane-watched")
	readyOf(t, watched, metav1.ConditionTrue)

	// A watched namespace naming an id outside its list, to make or to adopt, changes nothing and holds nothing.
	unlisted := declare(t, neighbour, "unlisted", "lane-unlisted")
	adopting := apply(t, neighbour, "adopting", raskv1alpha1.LakehouseProjectSpec{ID: "lane-watched", Admins: []string{bob}, Adopt: true})

	for _, key := range []client.ObjectKey{unlisted, adopting} {
		resource, ready := conditionOf[raskv1alpha1.LakehouseProject](t, key, controller.ConditionReady, metav1.ConditionFalse, controller.ReasonConflict)
		if !strings.Contains(ready.Message, "not allowed to declare") || len(resource.Finalizers) != 0 {
			t.Errorf("%s reports %q with finalizers %v, want the namespace's refusal and none", key, ready.Message, resource.Finalizers)
		}
	}

	if held := projectOf(t, "lane-watched"); held == nil || held.ManagedBy != byGit || slices.Contains(held.Admins, bob) {
		t.Errorf("the catalog holds %+v, want lane-watched git's and administered without bob", held)
	}

	var project raskv1alpha1.LakehouseProject
	if err := admin.Get(t.Context(), unwatched, &project); err != nil {
		t.Fatal(err)
	}

	if len(project.Status.Conditions) != 0 || project.Status.ObservedGeneration != 0 {
		t.Errorf("a resource in %s, which the operator does not watch, has status %+v", elsewhere, project.Status)
	}

	for _, id := range listedProjects(t) {
		if id == "lane-unwatched" || id == "lane-unlisted" {
			t.Errorf("the catalog holds %s, declared in a namespace the operator may not declare it from", id)
		}
	}
}

// audits counts the audit records in the collector's file that carry every attribute of want (audit.action,
// audit.subject, audit.resource, ...).
func audits(t *testing.T, want map[string]string) int {
	t.Helper()

	// Opened within the collector's directory, so the name the lane passes cannot reach outside it.
	file, err := os.OpenInRoot(filepath.Dir(auditFile), filepath.Base(auditFile))
	if os.IsNotExist(err) {
		return 0
	}

	if err != nil {
		t.Fatal(err)
	}

	defer closeBody(file)

	lines := bufio.NewScanner(file)
	lines.Buffer(make([]byte, 0, 1<<20), 16<<20)

	count := 0

	for lines.Scan() {
		var export otlpLogs
		if err := json.Unmarshal(lines.Bytes(), &export); err != nil {
			t.Fatalf("the collector wrote a line that is not OTLP JSON: %v", err)
		}

		for _, r := range export.records() {
			matches := true
			for key, value := range want {
				matches = matches && r[key] == value
			}

			if matches {
				count++
			}
		}
	}

	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}

	return count
}

// closeBody closes what the test read to its end; an error closing a read stream changes no reading the test made.
func closeBody(body io.Closer) {
	_ = body.Close()
}

// otlpLogs is the part of an OTLP JSON logs export the test reads.
type otlpLogs struct {
	ResourceLogs []struct {
		ScopeLogs []struct {
			LogRecords []struct {
				Attributes []struct {
					Key   string `json:"key"`
					Value struct {
						StringValue string `json:"stringValue"`
					} `json:"value"`
				} `json:"attributes"`
			} `json:"logRecords"`
		} `json:"scopeLogs"`
	} `json:"resourceLogs"`
}

// records is each log record's string attributes.
func (e otlpLogs) records() []map[string]string {
	out := []map[string]string{}

	for _, rl := range e.ResourceLogs {
		for _, sl := range rl.ScopeLogs {
			for _, lr := range sl.LogRecords {
				attrs := make(map[string]string, len(lr.Attributes))
				for _, a := range lr.Attributes {
					attrs[a.Key] = a.Value.StringValue
				}

				out = append(out, attrs)
			}
		}
	}

	return out
}
