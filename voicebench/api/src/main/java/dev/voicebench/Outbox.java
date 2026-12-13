package dev.voicebench;
import org.springframework.stereotype.Component;import org.springframework.scheduling.annotation.Scheduled;import org.springframework.transaction.annotation.Transactional;import software.amazon.awssdk.services.sqs.SqsClient;import software.amazon.awssdk.core.client.config.ClientOverrideConfiguration;import java.time.Duration;
@Component public class Outbox {
 private final Store s;private final String url=System.getenv("SQS_QUEUE_URL");private SqsClient sqs;
 Outbox(Store s){this.s=s;if(url!=null&&!url.isBlank())sqs=SqsClient.builder().overrideConfiguration(ClientOverrideConfiguration.builder().apiCallTimeout(Duration.ofSeconds(5)).build()).build();}
 @Scheduled(fixedDelay=1000) @Transactional public void publish(){s.db.update("UPDATE jobs SET status='dead' WHERE attempts>=4 AND status='leased' AND lease_until<now()");if(sqs==null)return;for(var row:s.rows("SELECT job_id FROM outbox WHERE sent_at IS NULL FOR UPDATE SKIP LOCKED LIMIT 10")){String id=row.get("job_id").toString();sqs.sendMessage(b->b.queueUrl(url).messageBody("{\"job_id\":\""+id+"\"}"));s.db.update("UPDATE outbox SET sent_at=now() WHERE job_id=?",row.get("job_id"));}}
}
