package dev.voicebench;
import com.fasterxml.jackson.databind.*;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.http.HttpStatus;
import java.util.*;
import java.nio.charset.StandardCharsets;

@RestController @RequestMapping("/api") public class EvaluationApi {
 private final Store s; EvaluationApi(Store s){this.s=s;}
 @GetMapping("/suites") Object suites(){return s.rows("SELECT id,name,definition FROM suites ORDER BY created_at DESC");}
 @PostMapping("/suites") Object create(@RequestBody JsonNode body){return s.suite(body);}
 @PostMapping("/runs") Object run(@RequestBody JsonNode body){return s.run(body);}
 @GetMapping("/runs") Object runs(){return s.rows("SELECT r.*,count(j.id) total,count(j.id) FILTER(WHERE j.status='completed') completed,count(j.id) FILTER(WHERE j.status='dead') dead FROM runs r LEFT JOIN jobs j ON j.run_id=r.id GROUP BY r.id ORDER BY r.created_at DESC");}
 @GetMapping("/runs/{id}") Object detail(@PathVariable UUID id){return s.detail(id);}
 @PostMapping("/jobs/claim") Object claim(@RequestBody JsonNode b){return s.claim(b.hasNonNull("job_id")?UUID.fromString(b.get("job_id").asText()):null);}
 @PostMapping("/jobs/{id}/heartbeat") Object heartbeat(@PathVariable UUID id,@RequestBody JsonNode b){return Map.of("renewed",s.db.update("UPDATE jobs SET lease_until=now()+interval '120 seconds' WHERE id=? AND lease_token=? AND status='leased'",id,UUID.fromString(b.path("lease_token").asText()))==1);}
 @PostMapping("/jobs/{id}/result") Object result(@PathVariable UUID id,@RequestBody JsonNode b){return s.result(id,b);}
}
@Service class Store {
 final JdbcTemplate db; final ObjectMapper json; Store(JdbcTemplate d,ObjectMapper j){db=d;json=j;}
 String encode(Object o){try{return json.writeValueAsString(o);}catch(Exception e){throw new IllegalArgumentException(e);}}
 JsonNode decode(Object o){try{return json.readTree(o.toString());}catch(Exception e){throw new IllegalArgumentException(e);}}
 List<Map<String,Object>> rows(String sql,Object...args){return db.queryForList(sql,args).stream().map(row->{Map<String,Object> m=new LinkedHashMap<>();row.forEach((k,v)->m.put(k,v instanceof org.postgresql.util.PGobject?decode(v):v));return m;}).toList();}
 @Transactional public Object suite(JsonNode b){if(!b.path("cases").isArray()||b.path("cases").isEmpty()||b.path("name").asText().isBlank())throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"name and non-empty cases required");Set<String> ids=new HashSet<>();for(JsonNode c:b.path("cases")){if(c.path("id").asText().isBlank()||!ids.add(c.path("id").asText())||c.path("input").path("text").asText().isBlank())throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"case IDs must be unique and input.text is required");}UUID id=UUID.randomUUID();db.update("INSERT INTO suites(id,name,definition) VALUES(?,?,?::jsonb)",id,b.path("name").asText(),encode(b));return Map.of("id",id);}
 @Transactional public Object run(JsonNode b){UUID suite=UUID.fromString(b.path("suite_id").asText());var found=rows("SELECT definition FROM suites WHERE id=?",suite);if(found.isEmpty())throw new ResponseStatusException(HttpStatus.NOT_FOUND,"suite not found");JsonNode configs=b.path("configs");if(!configs.isObject()||!configs.has("baseline")||!configs.has("candidate"))throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"baseline and candidate configurations required");UUID run=UUID.randomUUID();db.update("INSERT INTO runs(id,suite_id,name,configs) VALUES(?,?,?,?::jsonb)",run,suite,b.path("name").asText("Comparison"),encode(configs));JsonNode definition=(JsonNode)found.getFirst().get("definition");for(String variant:List.of("baseline","candidate")){for(JsonNode c:definition.path("cases")){String key=run+":"+variant+":"+c.path("id").asText();UUID job=UUID.nameUUIDFromBytes(key.getBytes(StandardCharsets.UTF_8));Map<String,Object> p=Map.of("case",c,"config",configs.path(variant),"clock",definition.path("clock"));db.update("INSERT INTO jobs(id,run_id,variant,case_id,payload) VALUES(?,?,?,?,?::jsonb)",job,run,variant,c.path("id").asText(),encode(p));db.update("INSERT INTO outbox(job_id) VALUES(?)",job);}}return Map.of("id",run);}
 Object detail(UUID id){var run=rows("SELECT * FROM runs WHERE id=?",id);if(run.isEmpty())throw new ResponseStatusException(HttpStatus.NOT_FOUND,"run not found");return Map.of("run",run.getFirst(),"results",rows("SELECT j.id,j.variant,j.case_id,j.status,j.attempts,r.body FROM jobs j LEFT JOIN results r ON r.job_id=j.id WHERE j.run_id=? ORDER BY j.case_id,j.variant",id));}
 @Transactional public Object claim(UUID requested){String where=requested==null?"":" AND id=?";Object[] args=requested==null?new Object[]{}:new Object[]{requested};var candidates=rows("SELECT * FROM jobs WHERE (status='pending' OR (status='leased' AND lease_until<now())) AND attempts<4"+where+" ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1",args);if(candidates.isEmpty()){if(requested!=null){var state=rows("SELECT status FROM jobs WHERE id=?",requested);if(!state.isEmpty()&&!List.of("completed","dead").contains(state.getFirst().get("status")))throw new ResponseStatusException(HttpStatus.CONFLICT,"job already leased");}return Map.of();}var job=candidates.getFirst();UUID token=UUID.randomUUID();db.update("UPDATE jobs SET status='leased',lease_token=?,lease_until=now()+interval '120 seconds',attempts=attempts+1 WHERE id=?",token,job.get("id"));return Map.of("id",job.get("id"),"lease_token",token,"payload",job.get("payload"));}
 @Transactional public Object result(UUID id,JsonNode b){var jobs=rows("SELECT status,lease_token FROM jobs WHERE id=? FOR UPDATE",id);if(jobs.isEmpty())throw new ResponseStatusException(HttpStatus.NOT_FOUND,"job not found");var j=jobs.getFirst();if(j.get("status").equals("completed"))return Map.of("stored",false,"duplicate",true);if(!j.get("status").equals("leased")||!Objects.toString(j.get("lease_token")).equals(b.path("lease_token").asText()))throw new ResponseStatusException(HttpStatus.CONFLICT,"stale lease");db.update("INSERT INTO results(job_id,body) VALUES(?,?::jsonb)",id,encode(b.path("result")));db.update("UPDATE jobs SET status='completed',lease_until=null WHERE id=?",id);return Map.of("stored",true,"duplicate",false);}
}
