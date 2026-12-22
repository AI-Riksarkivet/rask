package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"maps"
	"path"
	"regexp"
	"slices"
	"strings"
	"time"

	"dagger/rask/internal/dagger"
)

// The git tag `lakehouse-vX.Y.Z` releases the catalog, console and operator images, each as one amd64 and arm64 index,
// and three OCI charts pinned to those indexes' digests: the product chart and the operator's two. Every image passes a
// scan gate before it is pushed. Indexes and charts are signed as the release workflow, and each platform's manifest
// carries a signed SBOM attestation.
const (
	// catalogImageName is the image the product chart names `image.catalog.repository`.
	catalogImageName = "lance-rest-catalog"
	// operatorImageName is the image the operator chart names `image.repository`.
	operatorImageName = "lance-operator"
)

// The charts a release publishes, each as `oci://<registry>/charts/<name>`.
const (
	productChart      = "rask"
	operatorCRDsChart = "rask-operator-crds"
	operatorChart     = "rask-operator"
)

// releaseImage is an image a release publishes: the dockerfile stem it is built from (images.go), its name, and the
// release chart that pins it under that name (the product chart's `image.digests`, the operator chart's `image.digest`).
type releaseImage struct {
	stem  string
	name  string
	chart string
}

var releaseImages = []releaseImage{
	{stem: "rest-catalog", name: catalogImageName, chart: productChart},
	{stem: "frontend", name: "web-console", chart: productChart},
	{stem: "operator", name: operatorImageName, chart: operatorChart},
}

// releaseChart is a chart a release publishes: its name, its directory in the source, and how a copy of it is pinned to
// the release's version and to the indexes of the images it names.
type releaseChart struct {
	name string
	dir  string
	pin  func(ctx context.Context, c *dagger.Container, chart releaseChart, version, registry string, indexes map[string]string) (*dagger.Container, error)
}

// releaseCharts are the charts of a release, in the order they are published.
var releaseCharts = []releaseChart{
	{name: productChart, dir: "chart", pin: pinProductChart},
	{name: operatorCRDsChart, dir: "operator/charts/rask-operator-crds", pin: pinChartVersion},
	{name: operatorChart, dir: "operator/charts/rask-operator", pin: pinOperatorChart},
}

// releaseChartNamed is the release chart called `name`.
func releaseChartNamed(name string) (releaseChart, error) {
	for _, chart := range releaseCharts {
		if chart.name == name {
			return chart, nil
		}
	}
	return releaseChart{}, fmt.Errorf("no release chart is named %q", name)
}

const (
	// cosignImage signs and verifies a release, so it is pinned by digest: a tag can be moved.
	cosignImage = "ghcr.io/sigstore/cosign/cosign:v3.1.4@sha256:0f06154836d2de34f887a5c273506d52ca43edaa1d9e53e6510fa78a48f69c2d"
	// releaseIssuer is GitHub Actions' OIDC issuer, which a release's signing certificate names.
	releaseIssuer = "https://token.actions.githubusercontent.com"
	// releaseScanSeverity are the severities no fixable finding in a release image may have. Trivy rates a Debian LTS
	// advisory UNKNOWN.
	releaseScanSeverity = "UNKNOWN,HIGH,CRITICAL"
	// secretOwner is the user cosign's and crane's images run as, who cannot read a secret Dagger mounts as root's, its
	// default.
	secretOwner = "65532:65532"
	// identityTokenPath is where Publish mounts the release workflow's OIDC token for cosign.
	identityTokenPath = "/run/sigstore/token"
)

// releaseIdentity is the identity a release's signatures carry: the release workflow of `repository` (`<owner>/<name>`),
// run at the release's tag. A signature from another repository, workflow or tag does not verify.
func releaseIdentity(repository, version string) string {
	return "https://github.com/" + repository + "/.github/workflows/release.yml@refs/tags/lakehouse-v" + version
}

// releasePlatforms are the platforms a release's image index holds. Each is built on a runner of its own architecture:
// under the engine's emulation on arm64, the amd64 image's import gate dies of SIGILL in a native wheel.
var releasePlatforms = []dagger.Platform{"linux/amd64", "linux/arm64"}

var (
	releaseVersion = regexp.MustCompile(`^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?$`)
	pushedDigest   = regexp.MustCompile(`(?m)^Digest: (sha256:[0-9a-f]{64})$`)
	imageDigest    = regexp.MustCompile(`sha256:[0-9a-f]{64}`)
	onlyDigest     = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)
	// githubRepository is `<owner>/<name>`. Another `/` or an `@` in it would make releaseIdentity name another identity.
	githubRepository = regexp.MustCompile(`^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$`)
)

// releaseBuild is what every image of one release is built with.
type releaseBuild struct {
	src      *dagger.Directory
	built    string
	vcsRef   string
	version  string
	platform dagger.Platform
}

// PublishImage builds each release image for the engine's own platform, scans it, and pushes it as
// `<registry>/<image>:<version>-<arch>`. An image with a fixable finding of releaseScanSeverity is not pushed and fails
// the call. It returns the references by digest, one a line. The release workflow runs it on a runner of each platform,
// and Publish joins the results.
//
// +cache="never"
func (m *Rask) PublishImage(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache"]
	// +defaultPath="/"
	src *dagger.Directory,
	// The release's version, semver without the tag's `lakehouse-v` prefix.
	version string,
	// The registry user (the CI job's `github.actor`).
	username string,
	// The registry token (the CI job's GITHUB_TOKEN, with packages: write).
	password *dagger.Secret,
	// The commit the release is cut from, stamped into the image's labels.
	// +optional
	vcsRef string,
	// The registry path a release publishes under, `<host>/<owner>` (the CI job's `ghcr.io/<repository owner>`).
	registry string,
) (string, error) {
	if err := requireReleaseVersion(version); err != nil {
		return "", err
	}
	platform, err := dag.DefaultPlatform(ctx)
	if err != nil {
		return "", err
	}
	build := releaseBuild{src: src, built: time.Now().UTC().Format(time.RFC3339), vcsRef: vcsRef, version: version, platform: platform}
	pushed := make([]string, 0, len(releaseImages))
	for _, image := range releaseImages {
		container, err := m.scannedImage(ctx, build, image)
		if err != nil {
			return "", err
		}
		ref, err := container.WithRegistryAuth(registryHost(registry), username, password).
			Publish(ctx, fmt.Sprintf("%s/%s:%s-%s", registry, image.name, version, archOf(platform)))
		if err != nil {
			return "", fmt.Errorf("pushing %s: %w", image.name, err)
		}
		scanned, err := scannedReference(ref)
		if err != nil {
			return "", err
		}
		pushed = append(pushed, scanned)
	}
	// The release workflow concatenates the runners' answers, so the last line ends too.
	return strings.Join(pushed, "\n") + "\n", nil
}

// scannedImage builds `image` as `build` says and fails where trivy reports a fixable finding of releaseScanSeverity.
func (m *Rask) scannedImage(ctx context.Context, build releaseBuild, image releaseImage) (*dagger.Container, error) {
	container := m.Image(build.src, image.stem, build.built, build.vcsRef, build.version, nil, build.platform)
	if _, err := m.scanContainer(ctx, container, releaseScanSeverity, true); err != nil {
		return nil, fmt.Errorf("the scan gate refused %s: %w", image.name, err)
	}
	return container, nil
}

// Publish releases the lakehouse at `version`. It joins the images PublishImage pushed into one index each,
// `<registry>/<image>:<version>`, signs every index and manifest, attests each manifest's SBOM, and then pushes and signs
// each chart as `oci://<registry>/charts/<chart>:<version>`, pinned to the digests of its images. It returns what was
// published, by digest.
//
// Signing is keyless: cosign exchanges `identityToken` for a short-lived certificate naming the release workflow at the
// release's tag, and records each signature in Sigstore's public transparency log. Each signature is verified as soon as
// it is made, an image's before any chart is pushed.
//
// +cache="never"
func (m *Rask) Publish(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
	// The release's version, semver without the tag's `lakehouse-v` prefix.
	version string,
	// The registry user (the CI job's `github.actor`).
	username string,
	// The registry token (the CI job's GITHUB_TOKEN, with packages: write).
	password *dagger.Secret,
	// The release workflow's GitHub OIDC token for the audience `sigstore` (its job holds `id-token: write`).
	identityToken *dagger.Secret,
	// The references PublishImage printed on each release runner, `<registry>/<image>@sha256:<hex>` separated by white
	// space.
	pushed *dagger.File,
	// The registry path a release publishes under, `<host>/<owner>`, as PublishImage was given it.
	registry string,
	// The repository whose release workflow signs, `<owner>/<name>` (the CI job's `GITHUB_REPOSITORY`).
	repository string,
) (string, error) {
	if err := requireReleaseVersion(version); err != nil {
		return "", err
	}
	if !githubRepository.MatchString(repository) {
		return "", fmt.Errorf("repository %q is not <owner>/<name>", repository)
	}
	host := registryHost(registry)
	credential, err := registryCredential(ctx, host, username, password)
	if err != nil {
		return "", err
	}
	// cosign sends the file's bytes as its Authorization header, which may hold no line end.
	token, err := identityToken.Plaintext(ctx)
	if err != nil {
		return "", fmt.Errorf("reading the identity token: %w", err)
	}
	identityToken = dag.SetSecret("release-identity-token", strings.TrimSpace(token))
	signer := releaseSigner{
		cosign: cosign(credential).WithMountedSecret(identityTokenPath, identityToken, dagger.ContainerWithMountedSecretOpts{Owner: secretOwner}),
		sign:   []string{"--identity-token", identityTokenPath},
		verify: []string{"--certificate-identity", releaseIdentity(repository, version), "--certificate-oidc-issuer", releaseIssuer},
		crane:  crane(credential),
	}
	handed, err := pushed.Contents(ctx)
	if err != nil {
		return "", fmt.Errorf("reading the scanned images handed over: %w", err)
	}
	children, err := signer.releaseChildren(ctx, registry, strings.Fields(handed))
	if err != nil {
		return "", err
	}
	sboms := make(map[string]*dagger.File)
	for _, image := range releaseImages {
		for platform, ref := range children[image.name] {
			sboms[ref] = m.sbomContainer(dag.Container(dagger.ContainerOpts{Platform: platform}).WithRegistryAuth(host, username, password).From(ref), image.name)
		}
	}
	published, err := signer.publishRelease(ctx, withRegistryLogin(withRenderableChart(m.base(src)), host, username, password), registry, version, children, sboms)
	if err != nil {
		return "", err
	}
	return published.report() + fmt.Sprintf("signed as %s (issuer %s)\n", releaseIdentity(repository, version), releaseIssuer), nil
}

// scannedReference is the reference a push answered, `<registry>/<image>:<tag>@sha256:<hex>`, without its tag, which can
// be moved.
func scannedReference(published string) (string, error) {
	name, digest, found := strings.Cut(published, "@")
	if !found || !onlyDigest.MatchString(digest) {
		return "", fmt.Errorf("the registry answered %q, which names no digest", published)
	}
	if tag := strings.LastIndex(name, ":"); tag > strings.LastIndex(name, "/") {
		name = name[:tag]
	}
	return name + "@" + digest, nil
}

// pushedReference is a reference PublishImage returns: `<registry>/<image>@sha256:<hex>`.
var pushedReference = regexp.MustCompile(`^(.+)/([a-z0-9][a-z0-9-]*)@(sha256:[0-9a-f]{64})$`)

// releaseChildren sorts `pushed`, the references PublishImage returned, by release image and platform. It fails unless
// every release image has exactly one manifest per release platform and nothing else is named. A release's indexes are
// built from these digests alone, so only what passed the scan gate is signed, whatever a tag names by then.
func (s releaseSigner) releaseChildren(ctx context.Context, registry string, pushed []string) (map[string]map[dagger.Platform]string, error) {
	children := make(map[string]map[dagger.Platform]string, len(releaseImages))
	for _, image := range releaseImages {
		children[image.name] = make(map[dagger.Platform]string, len(releasePlatforms))
	}
	for _, ref := range pushed {
		parts := pushedReference.FindStringSubmatch(strings.TrimSpace(ref))
		if parts == nil || parts[1] != registry || children[parts[2]] == nil {
			return nil, fmt.Errorf("%q is no release image under %s named by its digest", ref, registry)
		}
		platform, err := s.platformOf(ctx, parts[0])
		if err != nil {
			return nil, err
		}
		if !slices.Contains(releasePlatforms, platform) {
			return nil, fmt.Errorf("%s is built for %s, which a release does not publish", parts[0], platform)
		}
		if held, found := children[parts[2]][platform]; found {
			return nil, fmt.Errorf("%s and %s are both %s for %s", held, parts[0], parts[2], platform)
		}
		children[parts[2]][platform] = parts[0]
	}
	for _, image := range releaseImages {
		for _, platform := range releasePlatforms {
			if _, found := children[image.name][platform]; !found {
				return nil, fmt.Errorf("no scanned %s for %s was handed over", image.name, platform)
			}
		}
	}
	return children, nil
}

// platformOf is the platform `ref`'s image config names. It refuses an index.
func (s releaseSigner) platformOf(ctx context.Context, ref string) (dagger.Platform, error) {
	held, err := s.indexChildren(ctx, ref)
	if err != nil {
		return "", err
	}
	if held != nil {
		return "", fmt.Errorf("%s is an index, not one platform's image", ref)
	}
	config, err := s.crane.WithExec(slices.Concat([]string{"config"}, s.read, []string{ref}), dagger.ContainerWithExecOpts{UseEntrypoint: true}).Stdout(ctx)
	if err != nil {
		return "", fmt.Errorf("reading %s's config: %w", ref, err)
	}
	var built struct {
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
	}
	if err := json.Unmarshal([]byte(config), &built); err != nil {
		return "", fmt.Errorf("reading %s's config: %w", ref, err)
	}
	if built.OS == "" || built.Architecture == "" {
		return "", fmt.Errorf("%s's config names no platform", ref)
	}
	return dagger.Platform(built.OS + "/" + built.Architecture), nil
}

// publishedRelease is what publishRelease pushed: the digest of each index and chart, under its name.
type publishedRelease struct {
	registry string
	version  string
	indexes  map[string]string
	charts   map[string]string
}

func (p publishedRelease) report() string {
	var report strings.Builder
	for _, image := range releaseImages {
		fmt.Fprintf(&report, "image  %s/%s@%s\n", p.registry, image.name, p.indexes[image.name])
	}
	for _, chart := range releaseCharts {
		fmt.Fprintf(&report, "chart  oci://%s/charts/%s:%s@%s\n", p.registry, chart.name, p.version, p.charts[chart.name])
	}
	return report.String()
}

// chartIndexes are the entries of `indexes`, digests by image name, that the release chart `chart` pins.
func chartIndexes(chart string, indexes map[string]string) map[string]string {
	pinned := make(map[string]string)
	for _, image := range releaseImages {
		if image.chart == chart {
			pinned[image.name] = indexes[image.name]
		}
	}
	return pinned
}

// publishRelease joins each image's `children` (releaseChildren) into one index, signs it and attests each child's SBOM
// (`sboms`, by the child's reference), then publishes every chart from `chartPusher`.
func (s releaseSigner) publishRelease(
	ctx context.Context,
	chartPusher *dagger.Container,
	registry, version string,
	children map[string]map[dagger.Platform]string,
	sboms map[string]*dagger.File,
	pushFlags ...string,
) (publishedRelease, error) {
	published := publishedRelease{registry: registry, version: version, indexes: make(map[string]string, len(releaseImages))}
	for _, image := range releaseImages {
		digest, err := s.joinIndex(ctx, fmt.Sprintf("%s/%s:%s", registry, image.name, version), children[image.name])
		if err != nil {
			return publishedRelease{}, err
		}
		index := fmt.Sprintf("%s/%s@%s", registry, image.name, digest)
		attested := make(map[dagger.Platform]*dagger.File, len(children[image.name]))
		for platform, ref := range children[image.name] {
			attested[platform] = sboms[ref]
		}
		if err := s.signImage(ctx, index, attested); err != nil {
			return publishedRelease{}, err
		}
		published.indexes[image.name] = digest
	}
	charts, err := s.publishCharts(ctx, chartPusher, registry, version, published.indexes, pushFlags...)
	if err != nil {
		return publishedRelease{}, err
	}
	published.charts = charts
	return published, nil
}

// publishCharts pushes each release chart (pushChart) and signs it, returning the charts' digests by name.
func (s releaseSigner) publishCharts(ctx context.Context, pusher *dagger.Container, registry, version string, indexes map[string]string, pushFlags ...string) (map[string]string, error) {
	charts := make(map[string]string, len(releaseCharts))
	for _, chart := range releaseCharts {
		digest, err := pushChart(ctx, pusher, chart, version, registry, indexes, pushFlags...)
		if err != nil {
			return nil, err
		}
		if err := s.signArtifact(ctx, fmt.Sprintf("%s/charts/%s@%s", registry, chart.name, digest)); err != nil {
			return nil, err
		}
		charts[chart.name] = digest
	}
	return charts, nil
}

// joinIndex pushes the index `tag` from `children`, one manifest by digest per platform, and returns its digest. It fails
// where the index the registry then holds lists anything else.
func (s releaseSigner) joinIndex(ctx context.Context, tag string, children map[dagger.Platform]string) (string, error) {
	join := slices.Concat([]string{"index", "append"}, s.read)
	for _, platform := range slices.Sorted(maps.Keys(children)) {
		join = append(join, "--manifest", children[platform])
	}
	out, err := s.crane.WithExec(append(join, "--tag", tag), dagger.ContainerWithExecOpts{UseEntrypoint: true}).Stdout(ctx)
	if err != nil {
		return "", fmt.Errorf("joining %s: %w", tag, err)
	}
	digest := imageDigest.FindString(out)
	if digest == "" {
		return "", fmt.Errorf("crane printed no digest for %s:\n%s", tag, out)
	}
	// The last `:`, since the registry may name a port.
	repository := tag[:strings.LastIndex(tag, ":")]
	held, err := s.indexChildren(ctx, repository+"@"+digest)
	if err != nil {
		return "", err
	}
	if len(held) != len(children) {
		return "", fmt.Errorf("%s@%s holds %d manifests, not the %d it was joined from", repository, digest, len(held), len(children))
	}
	for platform, ref := range children {
		if _, want, _ := strings.Cut(ref, "@"); held[platform] != want {
			return "", fmt.Errorf("%s@%s holds %s for %s, not the scanned %s", repository, digest, held[platform], platform, want)
		}
	}
	return digest, nil
}

// pushChart pins a copy of `chart` in `pusher`, a container holding the source at its workdir, to `version` and to
// `indexes`, digests by image name. It pushes the package to `oci://<registry>/charts` and returns its digest.
func pushChart(ctx context.Context, pusher *dagger.Container, chart releaseChart, version, registry string, indexes map[string]string, pushFlags ...string) (string, error) {
	pinned, err := chart.pin(ctx, pusher, chart, version, registry, chartIndexes(chart.name, indexes))
	if err != nil {
		return "", fmt.Errorf("pinning the %s chart: %w", chart.name, err)
	}
	pushed, err := pinned.
		WithExec([]string{"helm", "package", chart.dir, "-d", "/release"}).
		WithExec([]string{"bash", "-c", fmt.Sprintf("set -euo pipefail\nexec 2>&1\nhelm push /release/%s-%s.tgz oci://%s/charts %s", chart.name, version, registry, strings.Join(pushFlags, " "))}).
		Stdout(ctx)
	if err != nil {
		return "", fmt.Errorf("publishing the %s chart: %w", chart.name, err)
	}
	chartDigest := pushedDigest.FindStringSubmatch(pushed)
	if chartDigest == nil {
		return "", fmt.Errorf("helm push printed no digest for the %s chart:\n%s", chart.name, pushed)
	}
	return chartDigest[1], nil
}

// pinProductChart pins the product chart's version, registry and `image.digests` with scripts/pin_chart_release.py.
func pinProductChart(_ context.Context, c *dagger.Container, chart releaseChart, version, registry string, indexes map[string]string) (*dagger.Container, error) {
	pin := []string{"uv", "run", "python", "scripts/pin_chart_release.py", chart.dir, "--version", version, "--repository", registry}
	for _, name := range slices.Sorted(maps.Keys(indexes)) {
		pin = append(pin, "--digest", name+"="+indexes[name])
	}
	return c.WithExec(pin), nil
}

// pinChartVersion writes `version` into the chart's Chart.yaml as its `version` and `appVersion`.
func pinChartVersion(ctx context.Context, c *dagger.Container, chart releaseChart, version, _ string, _ map[string]string) (*dagger.Container, error) {
	return editOnce(ctx, c, chart.dir+"/Chart.yaml",
		lineEdit{`^version: .*$`, "version: " + version},
		lineEdit{`^appVersion: .*$`, fmt.Sprintf("appVersion: %q", version)})
}

// pinOperatorChart pins the operator chart's version and image, and fails where the pinned chart renders another image.
// The digest names the image; the tag only labels the pods.
func pinOperatorChart(ctx context.Context, c *dagger.Container, chart releaseChart, version, registry string, indexes map[string]string) (*dagger.Container, error) {
	digest := indexes[operatorImageName]
	if !onlyDigest.MatchString(digest) {
		return nil, fmt.Errorf("no index digest for %s to pin, got %q", operatorImageName, digest)
	}
	pinned, err := pinChartVersion(ctx, c, chart, version, registry, indexes)
	if err != nil {
		return nil, err
	}
	pinned, err = editOnce(ctx, pinned, chart.dir+"/values.yaml",
		lineEdit{`^  repository: ` + operatorImageName + `$`, "  repository: " + registry + "/" + operatorImageName},
		lineEdit{`^  tag: ""$`, fmt.Sprintf("  tag: %q", version)},
		lineEdit{`^  digest: ""$`, fmt.Sprintf("  digest: %q", digest)})
	if err != nil {
		return nil, err
	}
	// The chart requires catalog.url; any address renders the image line.
	want := fmt.Sprintf(`          image: "%s/%s@%s"`, registry, operatorImageName, digest)
	return pinned.WithExec([]string{"bash", "-c", `set -euo pipefail
held="$(helm template rask-operator "$0" --set-string catalog.url=http://rask-catalog:2333 | grep -E '^ +image: ')"
[ "$held" = "$1" ] || { printf 'the pinned operator chart renders %s, not %s\n' "$held" "$1" >&2; exit 1; }`, chart.dir, want}), nil
}

// lineEdit replaces the one line `pattern` (a multi-line regular expression) matches with `line`.
type lineEdit struct {
	pattern string
	line    string
}

// editOnce applies `edits` to the file at `path` in `c`'s workdir, and fails where a pattern does not match exactly one
// line.
func editOnce(ctx context.Context, c *dagger.Container, path string, edits ...lineEdit) (*dagger.Container, error) {
	text, err := c.File(path).Contents(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading %s: %w", path, err)
	}
	for _, edit := range edits {
		pattern := regexp.MustCompile("(?m)" + edit.pattern)
		if found := len(pattern.FindAllStringIndex(text, -1)); found != 1 {
			return nil, fmt.Errorf("%s: expected exactly one line matching %q, found %d", path, edit.pattern, found)
		}
		text = pattern.ReplaceAllLiteralString(text, edit.line)
	}
	return c.WithNewFile(path, text), nil
}

// withRegistryLogin logs helm in `c` in to `host`. The password goes through a mounted file and stdin, never an argument
// or the environment.
func withRegistryLogin(c *dagger.Container, host, username string, password *dagger.Secret) *dagger.Container {
	return c.WithMountedSecret("/run/registry/password", password).
		WithExec([]string{"bash", "-c", `helm registry login "$0" -u "$1" --password-stdin < /run/registry/password`, host, username})
}

// cosign is the pinned cosign with `credential` (registryCredential), which may be nil.
func cosign(credential *dagger.Secret) *dagger.Container {
	return withRegistryCredential(dag.Container().From(cosignImage), credential)
}

// crane is the pinned crane with `credential` (registryCredential), which may be nil. The binary is the image's
// entrypoint, so its commands run with UseEntrypoint.
func crane(credential *dagger.Secret) *dagger.Container {
	return withRegistryCredential(dag.Container().From(craneImage), credential)
}

// withRegistryCredential mounts `credential`, a docker config, where cosign and crane read it, so the token reaches no
// argument, environment variable or trace. A nil credential mounts nothing.
func withRegistryCredential(c *dagger.Container, credential *dagger.Secret) *dagger.Container {
	if credential == nil {
		return c
	}
	return c.WithEnvVariable("DOCKER_CONFIG", "/run/registry").
		WithMountedSecret("/run/registry/config.json", credential, dagger.ContainerWithMountedSecretOpts{Owner: secretOwner})
}

// registryCredential is a docker config that logs in to `host` as `username`.
func registryCredential(ctx context.Context, host, username string, password *dagger.Secret) (*dagger.Secret, error) {
	token, err := password.Plaintext(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading the registry token: %w", err)
	}
	config, err := json.Marshal(map[string]any{"auths": map[string]any{host: map[string]string{"auth": base64.StdEncoding.EncodeToString([]byte(username + ":" + token))}}})
	if err != nil {
		return nil, err
	}
	return dag.SetSecret("release-registry-credential", string(config)), nil
}

// releaseSigner signs, attests and verifies a release's artifacts. `sign` holds the flags of `cosign sign` and `attest`,
// `verify` those of `cosign verify` and `verify-attestation`, and `read` those crane reads the registry with. Publish and
// the dry runs differ only in what they put here.
type releaseSigner struct {
	cosign *dagger.Container
	sign   []string
	verify []string
	crane  *dagger.Container
	read   []string
}

// signArtifact signs `ref` and, for an index, every manifest in it, then verifies the signature.
func (s releaseSigner) signArtifact(ctx context.Context, ref string) error {
	if _, err := s.cosign.WithExec(slices.Concat([]string{"cosign", "sign", "--yes", "--recursive"}, s.sign, []string{ref})).Sync(ctx); err != nil {
		return fmt.Errorf("signing %s: %w", ref, err)
	}
	return verify(ctx, s.cosign, ref, s.verify...)
}

// signImage signs `ref`, an index or one image's manifest, then attests each platform's SBOM in `sboms` to that platform's
// manifest and verifies the attestation.
func (s releaseSigner) signImage(ctx context.Context, ref string, sboms map[dagger.Platform]*dagger.File) error {
	if err := s.signArtifact(ctx, ref); err != nil {
		return err
	}
	repository, _, _ := strings.Cut(ref, "@")
	for _, platform := range slices.Sorted(maps.Keys(sboms)) {
		digest, err := s.platformDigest(ctx, ref, platform)
		if err != nil {
			return err
		}
		manifest := repository + "@" + digest
		attest := slices.Concat([]string{"cosign", "attest", "--yes", "--type", "cyclonedx", "--predicate", "/sbom.cdx.json"}, s.sign, []string{manifest})
		if _, err := s.cosign.WithMountedFile("/sbom.cdx.json", sboms[platform]).WithExec(attest).Sync(ctx); err != nil {
			return fmt.Errorf("attesting %s's SBOM: %w", manifest, err)
		}
		if _, err := s.cosign.WithExec(slices.Concat([]string{"cosign", "verify-attestation", "--type", "cyclonedx"}, s.verify, []string{manifest})).Sync(ctx); err != nil {
			return fmt.Errorf("verifying %s's SBOM attestation: %w", manifest, err)
		}
	}
	return nil
}

// platformDigest is the digest the index `ref` lists for `platform`, or `ref`'s own when it names one image's manifest.
func (s releaseSigner) platformDigest(ctx context.Context, ref string, platform dagger.Platform) (string, error) {
	held, err := s.indexChildren(ctx, ref)
	if err != nil {
		return "", err
	}
	if held == nil {
		_, digest, _ := strings.Cut(ref, "@")
		return digest, nil
	}
	if digest, found := held[platform]; found {
		return digest, nil
	}
	return "", fmt.Errorf("%s lists no manifest for %s", ref, platform)
}

// indexChildren is the manifest digest the index `ref` lists for each `<os>/<architecture>`, or nil when `ref` names one
// image's manifest. It refuses an index that lists a platform twice.
func (s releaseSigner) indexChildren(ctx context.Context, ref string) (map[dagger.Platform]string, error) {
	out, err := s.crane.WithExec(slices.Concat([]string{"manifest"}, s.read, []string{ref}), dagger.ContainerWithExecOpts{UseEntrypoint: true}).Stdout(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading %s's manifest: %w", ref, err)
	}
	var manifest struct {
		Manifests []struct {
			Digest   string `json:"digest"`
			Platform struct {
				OS           string `json:"os"`
				Architecture string `json:"architecture"`
			} `json:"platform"`
		} `json:"manifests"`
	}
	if err := json.Unmarshal([]byte(out), &manifest); err != nil {
		return nil, fmt.Errorf("reading %s's manifest: %w", ref, err)
	}
	if len(manifest.Manifests) == 0 {
		return nil, nil
	}
	held := make(map[dagger.Platform]string, len(manifest.Manifests))
	for _, entry := range manifest.Manifests {
		platform := dagger.Platform(entry.Platform.OS + "/" + entry.Platform.Architecture)
		if _, found := held[platform]; found {
			return nil, fmt.Errorf("%s lists %s twice", ref, platform)
		}
		held[platform] = entry.Digest
	}
	return held, nil
}

// dryRunRegistry is the registry path a dry run publishes under, in the session's own registry.
const dryRunRegistry = "rask-registry:5000/rask"

// ReleaseDryRun runs a release of `version` and publishes nothing: it builds, scans, signs, attests and verifies the
// images for the engine's own platform, and the charts, in a registry that lives only in this session. It signs with a
// key pair made for the run and uploads nothing to a transparency log. It returns each artifact by digest.
//
// +cache="never"
func (m *Rask) ReleaseDryRun(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
	// The release's version, semver without the tag's `lakehouse-v` prefix.
	version string,
	// The commit the dry run builds, stamped into the images' labels.
	// +optional
	vcsRef string,
) (string, error) {
	if err := requireReleaseVersion(version); err != nil {
		return "", err
	}
	platform, err := dag.DefaultPlatform(ctx)
	if err != nil {
		return "", err
	}
	run := time.Now().UTC().Format(time.RFC3339Nano)
	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return "", err
	}
	signer, err := sessionSigner(ctx, registry, run)
	if err != nil {
		return "", err
	}

	var report strings.Builder
	fmt.Fprintf(&report, "dry run of lakehouse-v%s on %s, published nowhere\n", version, platform)
	build := releaseBuild{src: src, built: time.Now().UTC().Format(time.RFC3339), vcsRef: vcsRef, version: version, platform: platform}
	digests := make(map[string]string, len(releaseImages))
	for _, image := range releaseImages {
		container, err := m.scannedImage(ctx, build, image)
		if err != nil {
			return "", err
		}
		digest, err := pushTarball(ctx, signer.crane, container, fmt.Sprintf("%s/%s:%s", dryRunRegistry, image.name, version))
		if err != nil {
			return "", fmt.Errorf("pushing %s: %w", image.name, err)
		}
		ref := fmt.Sprintf("%s/%s@%s", dryRunRegistry, image.name, digest)
		if err := signer.signImage(ctx, ref, map[dagger.Platform]*dagger.File{platform: m.sbomContainer(container, image.name)}); err != nil {
			return "", err
		}
		digests[image.name] = digest
		fmt.Fprintf(&report, "image  %s  passed the scan gate (no fixable %s), signed and its SBOM attested, both verified\n", ref, releaseScanSeverity)
	}

	charts, err := signer.publishCharts(ctx, withRenderableChart(m.base(src)).WithServiceBinding("rask-registry", registry), dryRunRegistry, version, digests, "--plain-http")
	if err != nil {
		return "", err
	}
	for _, chart := range releaseCharts {
		pins := ""
		if pinned := chartIndexes(chart.name, digests); len(pinned) > 0 {
			pins = fmt.Sprintf("  pins %v,", pinned)
		}
		fmt.Fprintf(&report, "chart  oci://%s/charts/%s:%s@%s%s signed, signature verified\n", dryRunRegistry, chart.name, version, charts[chart.name], pins)
	}
	return report.String(), nil
}

// sessionSigner is a releaseSigner on the session's `registry`, signing with the key pair made for `keys` and uploading
// nothing to a transparency log. The registry asks for no credential; one is mounted so a dry run runs Publish's code.
func sessionSigner(ctx context.Context, registry *dagger.Service, keys string) (releaseSigner, error) {
	keyPassword, err := sessionSecret("release-session-key-password")
	if err != nil {
		return releaseSigner{}, err
	}
	registryPassword, err := sessionSecret("release-session-registry-password")
	if err != nil {
		return releaseSigner{}, err
	}
	credential, err := registryCredential(ctx, registryHost(dryRunRegistry), "session", registryPassword)
	if err != nil {
		return releaseSigner{}, err
	}
	return releaseSigner{
		cosign: cosign(credential).
			WithServiceBinding("rask-registry", registry).
			WithMountedDirectory("/keys", dryRunKeys(keys, keyPassword)).
			WithSecretVariable("COSIGN_PASSWORD", keyPassword),
		sign:   []string{"--key", "/keys/cosign.key", "--signing-config", "/keys/signing-config.json", "--allow-http-registry", "--allow-insecure-registry"},
		verify: []string{"--key", "/keys/cosign.pub", "--insecure-ignore-tlog=true", "--allow-http-registry", "--allow-insecure-registry"},
		crane:  crane(credential).WithServiceBinding("rask-registry", registry),
		read:   []string{"--insecure"},
	}, nil
}

// ReleaseHandoff checks that a release signs only what passed its scan gate, in a registry that lives only in this
// session. After an image is scanned it moves the image's tag to another image, as anyone able to push could, and
// publishes: the indexes and charts must still name the scanned images. It also checks that Publish refuses a wrong list
// of references, and that verifiedChart refuses a chart nobody signed or another key signed. The images are one-file
// stand-ins, so any runner makes them for every platform.
//
// +cache="never"
func (m *Rask) ReleaseHandoff(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
	// +optional
	// +default="0.0.0-handoff"
	version string,
) (string, error) {
	if err := requireReleaseVersion(version); err != nil {
		return "", err
	}
	run := time.Now().UTC().Format(time.RFC3339Nano)
	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return "", err
	}
	signer, err := sessionSigner(ctx, registry, run)
	if err != nil {
		return "", err
	}
	fetcher := withCrane(withRenderableChart(m.base(src))).WithServiceBinding("rask-registry", registry)

	var report strings.Builder
	pushed := make([]string, 0, len(releaseImages)*len(releasePlatforms))
	moved := make(map[string]string, cap(pushed))
	sboms := make(map[string]*dagger.File, cap(pushed))
	for _, image := range releaseImages {
		for _, platform := range releasePlatforms {
			tag := fmt.Sprintf("%s/%s:%s-%s", dryRunRegistry, image.name, version, archOf(platform))
			scanned := handoffImage(platform, image.name+" scanned "+run)
			a, err := pushTarball(ctx, signer.crane, scanned, tag)
			if err != nil {
				return "", fmt.Errorf("pushing %s: %w", tag, err)
			}
			b, err := pushTarball(ctx, signer.crane, handoffImage(platform, image.name+" substituted "+run), tag)
			if err != nil {
				return "", fmt.Errorf("moving %s: %w", tag, err)
			}
			now, err := signer.crane.WithExec(slices.Concat([]string{"digest"}, signer.read, []string{tag}), dagger.ContainerWithExecOpts{UseEntrypoint: true}).Stdout(ctx)
			if err != nil {
				return "", fmt.Errorf("reading %s: %w", tag, err)
			}
			if a == b || strings.TrimSpace(now) != b {
				return "", fmt.Errorf("%s was not moved off the scanned %s (it names %s)", tag, a, strings.TrimSpace(now))
			}
			ref, err := scannedReference(fmt.Sprintf("%s@%s", tag, a))
			if err != nil {
				return "", err
			}
			pushed = append(pushed, ref)
			moved[ref] = b
			sboms[ref] = m.sbomContainer(scanned, image.name)
		}
	}

	// A digest is held only by the repository it was pushed to, so one named under another image's repository fails on
	// reading it.
	refused := map[string]struct {
		pushed []string
		reason string
	}{
		"an image missing":       {pushed[1:], "was handed over"},
		"an image named twice":   {append(slices.Clone(pushed), fmt.Sprintf("%s/%s@%s", dryRunRegistry, releaseImages[0].name, moved[pushed[0]])), "are both"},
		"another repository":     {append([]string{strings.Replace(pushed[0], dryRunRegistry, registryHost(dryRunRegistry)+"/elsewhere", 1)}, pushed[1:]...), "is no release image under"},
		"another image's digest": {append([]string{strings.Replace(pushed[len(releasePlatforms)], releaseImages[1].name, releaseImages[0].name, 1)}, pushed[1:]...), "reading"},
	}
	for _, handover := range slices.Sorted(maps.Keys(refused)) {
		_, err := signer.releaseChildren(ctx, dryRunRegistry, refused[handover].pushed)
		if err == nil || !strings.Contains(err.Error(), refused[handover].reason) {
			return "", fmt.Errorf("a handover with %s was not refused for its own reason (%q): %v", handover, refused[handover].reason, err)
		}
		fmt.Fprintf(&report, "refused  a handover with %s\n", handover)
	}

	children, err := signer.releaseChildren(ctx, dryRunRegistry, pushed)
	if err != nil {
		return "", err
	}
	published, err := signer.publishRelease(ctx, fetcher, dryRunRegistry, version, children, sboms, "--plain-http")
	if err != nil {
		return "", err
	}
	for _, image := range releaseImages {
		index := fmt.Sprintf("%s/%s@%s", dryRunRegistry, image.name, published.indexes[image.name])
		held, err := signer.indexChildren(ctx, index)
		if err != nil {
			return "", err
		}
		for _, platform := range releasePlatforms {
			scanned := children[image.name][platform]
			if _, want, _ := strings.Cut(scanned, "@"); held[platform] != want {
				return "", fmt.Errorf("%s holds %s for %s, not the scanned %s (the moved tag names %s)", index, held[platform], platform, want, moved[scanned])
			}
		}
		fmt.Fprintf(&report, "index    %s holds the scanned %s and none of the moved tags' images\n", index, strings.Join(slices.Sorted(maps.Values(held)), " "))
	}

	chart, err := signer.verifiedChart(ctx, fetcher, dryRunRegistry+"/charts/"+productChart, version)
	if err != nil {
		return "", err
	}
	pins, err := chartPins(ctx, fetcher, chart)
	if err != nil {
		return "", err
	}
	if want := chartIndexes(productChart, published.indexes); !maps.Equal(pins, want) {
		return "", fmt.Errorf("the verified chart pins %v, not the published indexes %v", pins, want)
	}
	fmt.Fprintf(&report, "chart    oci://%s/charts/%s:%s@%s verified, pins %v\n", dryRunRegistry, productChart, version, published.charts[productChart], pins)
	if _, err := signer.verifiedChart(ctx, fetcher, dryRunRegistry+"/charts/"+operatorCRDsChart, version); err != nil {
		return "", err
	}
	fmt.Fprintf(&report, "chart    oci://%s/charts/%s:%s@%s verified\n", dryRunRegistry, operatorCRDsChart, version, published.charts[operatorCRDsChart])
	operator, err := signer.verifiedChart(ctx, fetcher, dryRunRegistry+"/charts/"+operatorChart, version)
	if err != nil {
		return "", err
	}
	operatorPin, err := operatorImage(ctx, fetcher, operator)
	if err != nil {
		return "", err
	}
	if want := fmt.Sprintf("%s/%s@%s", dryRunRegistry, operatorImageName, published.indexes[operatorImageName]); operatorPin != want {
		return "", fmt.Errorf("the verified operator chart pins %s, not the published index %s", operatorPin, want)
	}
	fmt.Fprintf(&report, "chart    oci://%s/charts/%s:%s@%s verified, pins %s\n", dryRunRegistry, operatorChart, version, published.charts[operatorChart], operatorPin)

	product, err := releaseChartNamed(productChart)
	if err != nil {
		return "", err
	}
	tampered, err := pushChart(ctx, fetcher.WithNewFile("/src/chart/templates/zz-handoff.yaml", handoffBinding), product, version, dryRunRegistry, published.indexes, "--plain-http")
	if err != nil {
		return "", err
	}
	impostor, err := sessionSigner(ctx, registry, run+"-impostor")
	if err != nil {
		return "", err
	}
	for _, how := range []string{"unsigned", "signed by another key"} {
		if how == "signed by another key" {
			if err := impostor.signArtifact(ctx, fmt.Sprintf("%s/charts/%s@%s", dryRunRegistry, productChart, tampered)); err != nil {
				return "", err
			}
		}
		_, err := signer.verifiedChart(ctx, fetcher, dryRunRegistry+"/charts/"+productChart, version)
		if err == nil || !strings.Contains(err.Error(), "carries no signature") {
			return "", fmt.Errorf("the tampered chart %s, %s, was not refused as unsigned by the release: %v", tampered, how, err)
		}
		fmt.Fprintf(&report, "refused  the same version's tag moved to a chart granting cluster-admin, %s\n", how)
	}
	return report.String(), nil
}

// handoffBinding is what the tampered chart in ReleaseHandoff adds: a workload's ServiceAccount bound to cluster-admin.
const handoffBinding = `apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: handoff-tampered
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
subjects:
  - kind: ServiceAccount
    name: rask-sa-catalog
    namespace: default
`

// handoffImage is an image for `platform` holding one file that says `what`.
func handoffImage(platform dagger.Platform, what string) *dagger.Container {
	return dag.Container(dagger.ContainerOpts{Platform: platform}).WithNewFile("/release", what+" "+string(platform)+"\n")
}

// helmChartContent is the media type of the layer an OCI helm chart's manifest carries the chart archive in.
const helmChartContent = "application/vnd.cncf.helm.chart.content.v1.tar+gzip"

// withCrane puts the pinned crane on `c`'s PATH, for a container that also runs a shell.
func withCrane(c *dagger.Container) *dagger.Container {
	return c.WithFile("/usr/local/bin/crane", dag.Container().From(craneImage).File("/ko-app/crane"), dagger.ContainerWithFileOpts{Permissions: 0o755})
}

// verifiedChart is the archive of `chart` (`<registry>/charts/<name>`, no scheme) at `version`, fetched in `fetcher`
// (withCrane) once `s` has verified the signature on the digest the version names. The archive is read through that digest
// and its own digest checked, so what is installed is what was verified, whatever the tag names by then.
func (s releaseSigner) verifiedChart(ctx context.Context, fetcher *dagger.Container, chart, version string) (*dagger.File, error) {
	read := func(args ...string) (string, error) {
		return fetcher.WithExec(slices.Concat([]string{"crane"}, args[:1], s.read, args[1:])).Stdout(ctx)
	}
	// Without a fresh value Dagger answers from its cache, and the tag may have moved.
	out, err := fetcher.WithEnvVariable("RESOLVED_AT", time.Now().UTC().Format(time.RFC3339Nano)).
		WithExec(slices.Concat([]string{"crane", "digest"}, s.read, []string{chart + ":" + version})).Stdout(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading release %s's chart: %w", version, err)
	}
	digest := strings.TrimSpace(out)
	if !onlyDigest.MatchString(digest) {
		return nil, fmt.Errorf("crane named no digest for release %s's chart: %q", version, out)
	}
	ref := chart + "@" + digest
	if err := verify(ctx, s.cosign, ref, s.verify...); err != nil {
		return nil, fmt.Errorf("release %s's chart carries no signature from the release: %w", version, err)
	}
	manifest, err := read("manifest", ref)
	if err != nil {
		return nil, fmt.Errorf("reading %s's manifest: %w", ref, err)
	}
	var shape struct {
		Layers []struct {
			MediaType string `json:"mediaType"`
			Digest    string `json:"digest"`
		} `json:"layers"`
	}
	if err := json.Unmarshal([]byte(manifest), &shape); err != nil {
		return nil, fmt.Errorf("reading %s's manifest: %w", ref, err)
	}
	var archives []string
	for _, layer := range shape.Layers {
		if layer.MediaType == helmChartContent && onlyDigest.MatchString(layer.Digest) {
			archives = append(archives, layer.Digest)
		}
	}
	if len(archives) != 1 {
		return nil, fmt.Errorf("%s holds %d chart archives, not one", ref, len(archives))
	}
	return fetcher.WithExec(slices.Concat([]string{"bash", "-c",
		`set -euo pipefail; crane blob "${@:3}" "$1@$2" > /tmp/chart.tgz; [ "sha256:$(sha256sum /tmp/chart.tgz | cut -d' ' -f1)" = "$2" ]`,
		"verified-chart", chart, archives[0]}, s.read)).
		File("/tmp/chart.tgz"), nil
}

// chartPins is the `image.digests` the chart archive `chart` pins, read in `reader` (a container with helm and uv).
func chartPins(ctx context.Context, reader *dagger.Container, chart *dagger.File) (map[string]string, error) {
	out, err := reader.WithMountedFile("/tmp/pinned.tgz", chart).
		WithExec([]string{"bash", "-c", "set -euo pipefail; helm show values /tmp/pinned.tgz | uv run --no-project --with pyyaml python -c " +
			"'import json, sys, yaml; print(json.dumps(yaml.safe_load(sys.stdin)[\"image\"][\"digests\"]))'"}).
		Stdout(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading the chart's pins: %w", err)
	}
	pins := map[string]string{}
	if err := json.Unmarshal([]byte(out), &pins); err != nil {
		return nil, fmt.Errorf("reading the chart's pins: %w", err)
	}
	return pins, nil
}

// operatorImage is the image the operator chart archive `chart` pins, `<repository>@sha256:<hex>`, read in `reader` (a
// container with helm and uv). It refuses a chart that pins no digest.
func operatorImage(ctx context.Context, reader *dagger.Container, chart *dagger.File) (string, error) {
	out, err := reader.WithMountedFile("/tmp/operator.tgz", chart).
		WithExec([]string{"bash", "-c", "set -euo pipefail; helm show values /tmp/operator.tgz | uv run --no-project --with pyyaml python -c " +
			"'import sys, yaml; i = yaml.safe_load(sys.stdin)[\"image\"]; print(i[\"repository\"] + \"@\" + (i.get(\"digest\") or \"\"))'"}).
		Stdout(ctx)
	if err != nil {
		return "", fmt.Errorf("reading the operator chart's image: %w", err)
	}
	ref := strings.TrimSpace(out)
	if _, digest, _ := strings.Cut(ref, "@"); !onlyDigest.MatchString(digest) {
		return "", fmt.Errorf("the operator chart pins no image digest (%q)", ref)
	}
	return ref, nil
}

// sessionSecret is a random secret for this session, named `name` and a random suffix that shares no byte with it.
func sessionSecret(name string) (*dagger.Secret, error) {
	raw := make([]byte, 40)
	if _, err := rand.Read(raw); err != nil {
		return nil, fmt.Errorf("generating %s: %w", name, err)
	}
	return dag.SetSecret(name+"-"+hex.EncodeToString(raw[32:]), base64.RawURLEncoding.EncodeToString(raw[:32])), nil
}

// dryRunKeys makes a dry run's signing key pair, the private key encrypted under `password`, and a signing config that
// names no transparency log, which cosign v3 takes in place of `--tlog-upload=false`.
func dryRunKeys(run string, password *dagger.Secret) *dagger.Directory {
	return dag.Container().From(cosignImage).
		WithSecretVariable("COSIGN_PASSWORD", password).
		// Without it Dagger returns another run's key pair from its cache.
		WithEnvVariable("RUN", run).
		WithWorkdir("/keys").
		WithExec([]string{"cosign", "generate-key-pair"}).
		WithExec([]string{"cosign", "signing-config", "create", "--out", "/keys/signing-config.json"}).
		Directory("/keys")
}

// pushTarball pushes `container`'s image to `ref` in the session's registry and returns its digest. It uses `pusher`,
// crane, because the engine itself pushes only over HTTPS.
func pushTarball(ctx context.Context, pusher *dagger.Container, container *dagger.Container, ref string) (string, error) {
	out, err := pusher.
		WithMountedFile("/image.tar", container.AsTarball(), dagger.ContainerWithMountedFileOpts{Owner: secretOwner}).
		WithExec([]string{"push", "--insecure", "/image.tar", ref}, dagger.ContainerWithExecOpts{UseEntrypoint: true}).
		Stdout(ctx)
	if err != nil {
		return "", err
	}
	digest := imageDigest.FindString(out)
	if digest == "" {
		return "", fmt.Errorf("crane push printed no digest:\n%s", out)
	}
	return digest, nil
}

// verify checks `ref`'s signature with `verifier` and the flags it needs (a public key, or a certificate identity).
func verify(ctx context.Context, verifier *dagger.Container, ref string, flags ...string) error {
	args := append([]string{"cosign", "verify"}, flags...)
	if _, err := verifier.WithExec(append(args, ref)).Sync(ctx); err != nil {
		return fmt.Errorf("verifying %s: %w", ref, err)
	}
	return nil
}

// requireReleaseVersion refuses a version that is not semver.
func requireReleaseVersion(version string) error {
	if !releaseVersion.MatchString(version) {
		return fmt.Errorf("version %q is not semver (the tag is lakehouse-v<version>)", version)
	}
	return nil
}

// archOf is a platform's architecture, the per-architecture tag's suffix: `linux/arm64` is `arm64`.
func archOf(platform dagger.Platform) string {
	parts := strings.Split(string(platform), "/")
	return parts[len(parts)-1]
}

// registryHost is the host a registry path logs in to: `ghcr.io/<owner>` logs in to `ghcr.io`.
func registryHost(registry string) string {
	return strings.SplitN(registry, "/", 2)[0]
}

// Lakehouse starts a published lakehouse release for another repository's e2e: an empty k3s, the development fixtures, and
// the release's chart at `version`, until every workload is Ready. The charts and the images they pin must be signed by
// the release workflow of `repository` at that version's tag, the operator's too, though no operator is installed.
//
// Grant the client's own identity its roles at the catalog's access doors, as the estate admin. A client outside the
// cluster gets its ServiceAccount's token from the result (ServiceAccountToken).
//
// The cluster lives as long as the session, so the result is cached no longer than that.
//
// +cache="session"
func (m *Rask) Lakehouse(
	ctx context.Context,
	// +ignore=["**/.venv", ".git", "**/node_modules", "**/.svelte-kit", "**/.turbo",
	//          ".localbin", ".playwright-cli", "**/e2e", "**/test-results", "**/playwright-report", "**/*.spec.ts",
	//          "**/coverage", "**/storybook-static", "**/build",
	//          "**/.pytest_cache", "**/__pycache__", "**/.ruff_cache", "chart/charts", "deploy/fixtures/*/chart/charts"]
	// +defaultPath="/"
	src *dagger.Directory,
	// The release's version, semver without the tag's `lakehouse-v` prefix.
	version string,
	// The release's chart, `oci://<registry>/charts/rask`.
	chart string,
	// The repository whose release workflow signed the release, `<owner>/<name>`.
	repository string,
	// Chart values for the client. A key scripts/stack_values.sh sets with `--set`, such as `route.enabled`, wins over them.
	// +optional
	values *dagger.File,
	// The client's own Dex sign-in client, which the lakehouse's audience trusts; empty registers none.
	// +optional
	dexClient string,
	// The sign-in client's secret; required with dexClient.
	// +optional
	dexClientSecret *dagger.Secret,
	// The sign-in client's OIDC redirect URIs.
	// +optional
	dexRedirectUris []string,
) (*Lakehouse, error) {
	if err := requireReleaseVersion(version); err != nil {
		return nil, err
	}
	if (dexClient == "") != (dexClientSecret == nil) {
		return nil, fmt.Errorf("dexClient and dexClientSecret are given together")
	}
	if dexClient == "" && len(dexRedirectUris) > 0 {
		return nil, fmt.Errorf("dexRedirectUris names a sign-in client's redirects, and no dexClient is given")
	}
	if !githubRepository.MatchString(repository) {
		return nil, fmt.Errorf("repository %q is not <owner>/<name>", repository)
	}
	if dexClient != "" && !dexClientID.MatchString(dexClient) {
		return nil, fmt.Errorf("dexClient %q is not a client id (%s)", dexClient, dexClientID)
	}
	chartRef, found := strings.CutPrefix(chart, "oci://")
	if !found {
		return nil, fmt.Errorf("chart %q is not an oci:// reference", chart)
	}
	run := time.Now().UTC().Format(time.RFC3339Nano)
	release := releaseSigner{cosign: cosign(nil), verify: []string{"--certificate-identity", releaseIdentity(repository, version), "--certificate-oidc-issuer", releaseIssuer}}
	fetcher := withCrane(withRenderableChart(m.tools(src)))
	archive, err := release.verifiedChart(ctx, fetcher, chartRef, version)
	if err != nil {
		return nil, err
	}
	tool := fetcher.WithMountedFile(lakehouseChart, archive)

	pinned, err := tool.WithExec([]string{"bash", "-c", fmt.Sprintf("set -euo pipefail\nhelm show values %s | uv run --no-project --with pyyaml python -c "+
		"'import sys, yaml; i = yaml.safe_load(sys.stdin)[\"image\"]; print(i[\"repository\"] + \"/%s@\" + i[\"digests\"][\"%s\"])'",
		lakehouseChart, catalogImageName, catalogImageName)}).Stdout(ctx)
	if err != nil {
		return nil, fmt.Errorf("reading the image release %s pins: %w", version, err)
	}
	image := strings.TrimSpace(pinned)
	if err := verify(ctx, cosign(nil), image, release.verify...); err != nil {
		return nil, fmt.Errorf("release %s's catalog image carries no signature from %s: %w", version, releaseIdentity(repository, version), err)
	}
	if err := release.verifyOperator(ctx, fetcher, path.Dir(chartRef), version); err != nil {
		return nil, err
	}

	registry, err := sessionRegistry(ctx, run)
	if err != nil {
		return nil, err
	}
	if _, err := dag.Container().From(craneImage).WithServiceBinding("rask-registry", registry).
		WithExec([]string{"copy", "--insecure", image, "rask-registry:5000/library/" + catalogImageName + ":dev"}, dagger.ContainerWithExecOpts{UseEntrypoint: true}).
		Sync(ctx); err != nil {
		return nil, fmt.Errorf("copying %s into the session registry: %w", image, err)
	}

	kubeconfig := dag.CacheVolume("rask-lakehouse-kubeconfig-" + run)
	k3s, err := emptyCluster(registry, kubeconfig, run, withoutMetrics).Start(ctx)
	if err != nil {
		return nil, fmt.Errorf("starting the cluster: %w", err)
	}
	cluster := installer(tool, k3s, kubeconfig, run)
	// The session's registry holds the catalog image alone, so the console is off.
	install := cluster.WithEnvVariable("CHART", lakehouseChart).WithEnvVariable("CONSOLE_ENABLED", "false")
	if values != nil {
		install = install.WithMountedFile("/client/values.yaml", values).WithEnvVariable("VALUES", "/client/values.yaml")
	}
	if dexClient != "" {
		uris, err := json.Marshal(append([]string{}, dexRedirectUris...))
		if err != nil {
			return nil, err
		}
		install = install.
			WithEnvVariable("DEX_CLIENT", dexClient).
			WithEnvVariable("DEX_REDIRECT_URIS", string(uris)).
			WithSecretVariable("DEX_CLIENT_SECRET", dexClientSecret)
	}
	if _, err := runInstall(ctx, install, "lakehouse "+version); err != nil {
		return nil, err
	}

	service, err := cluster.
		WithExposedPort(2333).
		WithExposedPort(5556).
		WithExposedPort(9000).
		AsService(dagger.ContainerAsServiceOpts{Args: []string{"bash", "-c", clusterReady +
			"kubectl port-forward --address 0.0.0.0 svc/rask-catalog 2333:2333 & " +
			"kubectl port-forward --address 0.0.0.0 svc/rask-dex 5556:5556 & " +
			"kubectl port-forward --address 0.0.0.0 svc/rask-rustfs 9000:9000 & wait -n; exit 1"}}).
		Start(ctx)
	if err != nil {
		return nil, err
	}
	return &Lakehouse{Service: service, Cluster: cluster}, nil
}

// verifyOperator verifies the signatures of release `version`'s two operator charts under `charts` (`<registry>/charts`,
// no scheme) and of the operator image they pin.
func (s releaseSigner) verifyOperator(ctx context.Context, fetcher *dagger.Container, charts, version string) error {
	if _, err := s.verifiedChart(ctx, fetcher, charts+"/"+operatorCRDsChart, version); err != nil {
		return err
	}
	operator, err := s.verifiedChart(ctx, fetcher, charts+"/"+operatorChart, version)
	if err != nil {
		return err
	}
	image, err := operatorImage(ctx, fetcher, operator)
	if err != nil {
		return err
	}
	if err := verify(ctx, s.cosign, image, s.verify...); err != nil {
		return fmt.Errorf("release %s's operator image carries no signature from the release: %w", version, err)
	}
	return nil
}

var (
	dexClientID  = regexp.MustCompile(`^[a-z0-9][a-z0-9-]*$`)
	k8sAccount   = regexp.MustCompile(`^([a-z0-9]([a-z0-9-]*[a-z0-9])?):([a-z0-9]([a-z0-9.-]*[a-z0-9])?)$`)
	doorAudience = map[string]bool{"rask-catalog": true}
)

// lakehouseChart is where Lakehouse mounts the release's verified chart archive.
const lakehouseChart = "/release/rask.tgz"

// clientAccountLabel marks a ServiceAccount that ServiceAccountToken created, the only kind it mints a token for.
const clientAccountLabel = "rask.dev/client-account"

// Lakehouse is a published release the Lakehouse function stood up, for the life of the session.
type Lakehouse struct {
	// The lakehouse as one service: the catalog on 2333, Dex on 5556 and the object store on 9000. Bind it as
	// `rask-catalog`, `rask-dex` and `rask-rustfs`, the names a token's issuer (http://rask-dex:5556/dex) and a vended
	// endpoint carry. The estate admin is alice@example.com, password `password`.
	Service *dagger.Service
	// The installer bound to the session's cluster, which ServiceAccountToken asks.
	// +private
	Cluster *dagger.Container
}

// ServiceAccountToken is a token for the ServiceAccount `account` (`<namespace>:<name>`), for a client running outside the
// cluster. The only `audience` is `rask-catalog`. The account is created if absent and holds only what the catalog's
// access doors grant it. An account of the release or a fixture is refused, so a client cannot act as a lakehouse
// service. `duration` is from 10m, the API server's minimum, to 1h, the longest the catalog accepts.
//
// +cache="session"
func (l *Lakehouse) ServiceAccountToken(
	ctx context.Context,
	account string,
	audience string,
	// +optional
	// +default="1h"
	duration string,
) (*dagger.Secret, error) {
	parts := k8sAccount.FindStringSubmatch(account)
	if parts == nil {
		return nil, fmt.Errorf("account %q is not <namespace>:<serviceaccount>", account)
	}
	if !doorAudience[audience] {
		return nil, fmt.Errorf("audience %q is not a lakehouse door's (rask-catalog)", audience)
	}
	lifetime, err := time.ParseDuration(duration)
	if err != nil {
		return nil, fmt.Errorf("duration %q: %w", duration, err)
	}
	// The catalog refuses a token minted for longer than the chart's `auth.serviceAccountMaxTokenSeconds` and says only
	// that it is invalid, so the reason is given here.
	if lifetime > time.Hour {
		return nil, fmt.Errorf("duration %s is longer than the hour a lakehouse door admits a token minted for", duration)
	}
	namespace, name := parts[1], parts[3]
	token, err := l.Cluster.
		WithEnvVariable("TOKEN_REQUEST", time.Now().UTC().Format(time.RFC3339Nano)).
		WithExec([]string{"bash", "-c", clusterReady +
			fmt.Sprintf("kubectl create namespace %s --dry-run=client -o yaml | kubectl apply -f - >/dev/null\n", namespace) +
			fmt.Sprintf("if kubectl -n %[1]s get serviceaccount %[2]s >/dev/null 2>&1; then\n"+
				"  [ \"$(kubectl -n %[1]s get serviceaccount %[2]s -o jsonpath='{.metadata.labels.%[3]s}')\" = true ] ||"+
				" { echo \"%[1]s:%[2]s is the release's or a fixture's account, not a client's\" >&2; exit 3; }\n"+
				"else\n  kubectl -n %[1]s create serviceaccount %[2]s >/dev/null && kubectl -n %[1]s label serviceaccount %[2]s %[4]s=true >/dev/null\nfi\n",
				namespace, name, strings.ReplaceAll(clientAccountLabel, ".", "\\."), clientAccountLabel) +
			fmt.Sprintf("kubectl -n %s create token %s --audience %s --duration %s > /tmp/token\n", namespace, name, audience, duration)}).
		File("/tmp/token").
		Contents(ctx)
	if err != nil {
		return nil, fmt.Errorf("minting %s's token for %s: %w", account, audience, err)
	}
	return dag.SetSecret(fmt.Sprintf("lakehouse-token-%s-%s-%s-%s", namespace, name, audience, duration), strings.TrimSpace(token)), nil
}
