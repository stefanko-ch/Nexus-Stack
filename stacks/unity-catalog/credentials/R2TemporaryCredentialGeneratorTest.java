import ch.nexusstack.unitycatalog.R2TemporaryCredentialGenerator;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.unitycatalog.server.service.credential.CredentialContext;
import io.unitycatalog.server.service.credential.CredentialContext.Privilege;
import io.unitycatalog.server.utils.NormalizedURL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.Arrays;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Optional;
import java.util.Set;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import software.amazon.awssdk.services.sts.model.Credentials;

/**
 * Checks what the minted credentials allow. The Dockerfile runs it while it builds the
 * image, so a failure fails the build.
 *
 * <p>{@link #allows} stands in for R2. It applies the rule that was measured against a
 * live bucket: an entry in {@code objectPaths} matches one key, an entry in
 * {@code prefixPaths} matches as a plain string. Whether R2 still behaves that way, this
 * test cannot tell.
 *
 * <p>Run without arguments it expects the variables set in the Dockerfile. With the name
 * of a variable, it expects the constructor to refuse and to name that variable.
 */
public class R2TemporaryCredentialGeneratorTest {

  private static final Set<Privilege> READ = Set.of(Privilege.SELECT);
  private static final Set<Privilege> WRITE = Set.of(Privilege.SELECT, Privilege.UPDATE);

  public static void main(String[] args) throws Exception {
    if (args.length == 1) {
      refusesWithout(args[0]);
      return;
    }
    confinesTheTokenToTheTable();
    coversEveryRequestedLocation();
    doesNotNarrowTheBucketRoot();
    grantsWriteOnlyForUpdate();
    signsWhatR2Verifies();
    System.out.println("R2TemporaryCredentialGenerator: all checks passed");
  }

  private static void confinesTheTokenToTheTable() throws Exception {
    for (String location : new String[] {"s3://lake/data/tbl", "s3://lake/data/tbl/"}) {
      JsonNode claims = claims(mint(READ, location));
      check(allows(claims, "data/tbl/part-0.parquet"), "a file of the table is out of reach");
      // S3A looks the bare key up before it creates a table.
      check(allows(claims, "data/tbl"), "the table's own key is out of reach");
      check(!allows(claims, "data/tbl2/leak.txt"), "the table next to it is reachable");
      check(!allows(claims, "data/other.txt"), "the folder above is reachable");
    }
  }

  private static void coversEveryRequestedLocation() throws Exception {
    JsonNode claims = claims(mint(READ, "s3://lake/a", "s3://lake/b/c"));
    check(allows(claims, "a/x") && allows(claims, "b/c/x"), "a requested location is missing");
    check(!allows(claims, "b/x"), "a location that was not requested is reachable");
  }

  private static void doesNotNarrowTheBucketRoot() throws Exception {
    // A claim with the other location only would silently deny the root.
    for (String[] locations : new String[][] {{"s3://lake"}, {"s3://lake/a", "s3://lake/"}}) {
      check(!claims(mint(READ, locations)).has("paths"), "a bucket root was narrowed");
    }
  }

  private static void grantsWriteOnlyForUpdate() throws Exception {
    check(scope(READ).equals("object-read-only"), "SELECT does not give a read-only token");
    check(scope(Set.of()).equals("object-read-only"), "no privilege does not give a read-only token");
    check(scope(WRITE).equals("object-read-write"), "UPDATE does not give write access");
    check(scope(Set.of(Privilege.UPDATE)).equals("object-read-write"), "UPDATE alone gives no write access");
  }

  private static String scope(Set<Privilege> privileges) throws Exception {
    return claims(mint(privileges, "s3://lake/data/tbl")).get("scope").asText();
  }

  private static void signsWhatR2Verifies() throws Exception {
    Credentials minted = mint(READ, "s3://lake/data/tbl");
    String jwt = jwt(minted);
    JsonNode claims = claims(minted);

    JsonNode header = json(jwt.split("\\.")[0]);
    check(header.get("alg").asText().equals("HS256"), "the token names another algorithm");

    String input = jwt.substring(0, jwt.lastIndexOf('.'));
    Mac mac = Mac.getInstance("HmacSHA256");
    mac.init(new SecretKeySpec(env("R2_SECRET_ACCESS_KEY").getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
    byte[] signature = Base64.getUrlDecoder().decode(jwt.substring(jwt.lastIndexOf('.') + 1));
    check(Arrays.equals(signature, mac.doFinal(input.getBytes(StandardCharsets.UTF_8))),
        "the signature does not match the parent secret");

    byte[] digest = MessageDigest.getInstance("SHA-256").digest(jwt.getBytes(StandardCharsets.UTF_8));
    check(minted.secretAccessKey().equals(HexFormat.of().formatHex(digest)),
        "the temporary secret is not the digest of the token");
    check(minted.accessKeyId().equals(env("R2_ACCESS_KEY_ID")), "the access key ID changed");

    check(claims.get("bucket").asText().equals("lake"), "wrong bucket");
    check(claims.get("sub").asText().equals(env("R2_ACCOUNT_ID")), "wrong account");
    check(claims.get("iss").asText().equals(env("R2_ACCESS_KEY_ID")), "wrong issuer");
    check(claims.get("aud").asText().equals(env("R2_ENDPOINT_HOST")), "wrong endpoint");
    long issued = claims.get("iat").asLong();
    long expires = claims.get("exp").asLong();
    // A minute either way, so that a clock correction does not fail the build.
    check(Math.abs(issued - Instant.now().getEpochSecond()) <= 60, "wrong issue time");
    check(expires - issued == Long.parseLong(env("R2_TOKEN_TTL_SECONDS")), "wrong lifetime");
    check(minted.expiration().getEpochSecond() == expires, "the client is told another expiry");
  }

  private static void refusesWithout(String variable) {
    try {
      new R2TemporaryCredentialGenerator();
    } catch (IllegalStateException e) {
      check(e.getMessage().startsWith(variable), "the error does not name " + variable);
      check(!e.getMessage().contains("parent-secret"), "the error shows the secret");
      return;
    }
    check(false, variable + " was accepted");
  }

  /** R2's answer to a request for this key, as measured. No claim means the whole bucket. */
  private static boolean allows(JsonNode claims, String key) {
    JsonNode paths = claims.get("paths");
    if (paths == null) {
      return true;
    }
    for (JsonNode object : paths.get("objectPaths")) {
      if (key.equals(object.asText())) {
        return true;
      }
    }
    for (JsonNode prefix : paths.get("prefixPaths")) {
      if (key.startsWith(prefix.asText())) {
        return true;
      }
    }
    return false;
  }

  private static Credentials mint(Set<Privilege> privileges, String... locations) {
    return new R2TemporaryCredentialGenerator()
        .generate(
            CredentialContext.builder()
                .storageBase(NormalizedURL.from("s3://lake"))
                .privileges(privileges)
                .locations(Arrays.stream(locations).map(NormalizedURL::from).toList())
                .credentialDAO(Optional.empty())
                .build());
  }

  private static String jwt(Credentials minted) {
    String token =
        new String(Base64.getDecoder().decode(minted.sessionToken()), StandardCharsets.UTF_8);
    check(token.startsWith("jwt/"), "the session token does not start with jwt/");
    return token.substring("jwt/".length());
  }

  private static JsonNode claims(Credentials minted) throws Exception {
    return json(jwt(minted).split("\\.")[1]);
  }

  private static JsonNode json(String part) throws Exception {
    return new ObjectMapper().readTree(Base64.getUrlDecoder().decode(part));
  }

  private static String env(String name) {
    return System.getenv(name);
  }

  private static void check(boolean passed, String failure) {
    if (!passed) {
      throw new AssertionError(failure);
    }
  }
}
